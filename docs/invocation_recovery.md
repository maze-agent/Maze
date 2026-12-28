# Model invocation recovery

Use `maze.inference.chat` for a non-streaming OpenAI-compatible chat endpoint, including a Maze-managed model route. The example workflows use this same client. Each call returns a string. Recovery records stay in the task's fault-tolerance trace.

```python
from maze import task
from maze.inference import chat

@task(max_retries=1, timeout_seconds=90)
def extract(question, model, base_url):
    result = chat(
        [{"role": "user", "content": question}],
        model=model,
        base_url=base_url,
        max_tokens=512,
        max_tokens_limit=1024,
        timeout=60,
        response_format={
            "type": "json_schema",
            "json_schema": {
                "name": "answer",
                "schema": {
                    "type": "object",
                    "properties": {"answer": {"type": "string"}},
                    "required": ["answer"],
                },
            },
        },
    )
    return {"result": result}
```

## Choosing the output contract

- Ordinary text may stop at the requested token limit. Set `require_complete=True` to treat a length stop as truncation.
- `response_format={"type": "json_object"}` requires a JSON object. For a specific shape use `json_schema` as above. Maze validates the schema locally and rejects external references.
- For a tool request pass a nonempty `tools` list of OpenAI function definitions. Maze asks for exactly one tool, checks the name and validates its arguments. The returned string encodes an object containing `name` and `arguments`. Tool execution and authorization remain with the caller.
- Choose one structured contract per call. The provider must support the requested OpenAI options. Direct SDK calls and user-defined `model.generate()` are outside this client.

## What happens on failure

For structured output, a length stop takes priority over a parse failure. Set `max_tokens_limit` to allow expansion above the initial `max_tokens`. Without an explicit higher limit, the initial budget is the cap. The retry requests at most twice the initial budget. Providing `context_window` also caps the request at the window minus the reported prompt token count. When the window was supplied but usage is missing, expansion is skipped.

A unique, valid JSON object or array surrounded by prose or a Markdown fence can be extracted without another request. Ambiguous data, duplicate keys and incomplete values are rejected. If validation fails, Maze can repeat the request with a format-specific hint. It never fills in missing values or executes a tool.

A 429, 502, 503 or 504 response, timeout or transient connection failure can trigger a retry against the same endpoint. The client honors a numeric or HTTP-date `Retry-After`, with a default delay of one second for transient failures. A longer task backoff takes precedence. The client skips delays that would exhaust the remaining call, task or workflow time. Existing GPU OOM and worker recovery policies still apply.

## Retry accounting and inspection

Each task shares its retry budget across model calls and task retries. At most one extra model request is permitted for invocation recovery. Set `max_retries=0` or omit `invocation_error` from a custom `retry_on` list to disable extra requests. Local JSON cleanup does not spend the budget. Outside a Maze task the client permits one recovery request per call. Use this client only for inference endpoints safe to call again. Remote providers may charge for repeated requests.

The task details panel and `fault_tolerance.invocations` show the reason, recovery action, task attempt, model call number, token limits, backoff, outcome and extra request time. A repaired task may still show attempt 1 because its Python body ran once. A terminal invocation error does not schedule another task execution. A task that spent time on an extra model request is excluded from the duration EMA both live and when restoring snapshots.
