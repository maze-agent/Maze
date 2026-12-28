import type { FaultToleranceTrace } from '@/types/workflow';

const reasons: Record<string, string> = {
  max_tokens_insufficient: 'Output truncated', json_parse_failed: 'Invalid JSON',
  schema_validation_failed: 'Schema mismatch', tool_invocation_args_invalid: 'Invalid tool arguments',
  rate_limited: 'Rate limited', service_unavailable: 'Service unavailable',
  connection_error: 'Connection error', timeout: 'Timeout',
  retry_budget_exhausted: 'Retry budget exhausted', retry_disabled: 'Retries disabled',
  deadline_exceeded: 'Deadline exceeded', token_limit: 'Token limit reached',
  invalid_response: 'Invalid response', http_error: 'HTTP error', model_error: 'Model error',
  json_wrapped: 'Extra text around JSON',
};

const actions: Record<string, string> = {
  clean_json: 'Extract JSON', increase_tokens: 'Increase token budget',
  regenerate: 'Regenerate', retry_http: 'Retry request', none: 'No action',
};

function label(labels: Record<string, string>, key: string): string {
  return Object.prototype.hasOwnProperty.call(labels, key) ? labels[key] : 'Unknown';
}

function measured(n?: number): n is number {
  return typeof n === 'number' && Number.isFinite(n) && n >= 0;
}

// Render only known codes and measurements. Error payloads can contain request data.
export function invocationRecovery(trace?: FaultToleranceTrace) {
  if (!Array.isArray(trace?.invocations)) return null;
  const events = trace.invocations.filter(entry => entry && typeof entry === 'object');
  if (!events.length) return null;
  const rows = events.map(event => {
    const details = [label(reasons, event.reason), label(actions, event.action)];
    if (measured(event.old_max_tokens) && measured(event.new_max_tokens)) {
      details.push(event.old_max_tokens + ' → ' + event.new_max_tokens + ' tokens');
    }
    if (measured(event.backoff_seconds)) details.push(event.backoff_seconds + ' s backoff');
    if (event.final_reason && event.final_reason !== event.reason) details.push(label(reasons, event.final_reason));
    if (measured(event.elapsed_ms)) details.push(Number(event.elapsed_ms.toFixed(2)) + ' ms');
    return {
      attempt: measured(event.attempt) ? event.attempt : '–',
      call: measured(event.call) ? event.call : '–',
      status: ['recovered', 'failed', 'skipped'].includes(event.status) ? event.status : 'unknown',
      details: details.join(' · '),
    };
  });
  const summary = ['recovered', 'failed', 'skipped'].flatMap(status => {
    const count = rows.filter(row => row.status === status).length;
    return count ? [count + ' ' + status] : [];
  });
  if (events.every(event => measured(event.elapsed_ms))) {
    const total = events.reduce((sum, event) => sum + (event.elapsed_ms ?? 0), 0);
    summary.push('+' + Number(total.toFixed(2)) + ' ms');
  }
  return { summary: summary.join(' · '), rows };
}
