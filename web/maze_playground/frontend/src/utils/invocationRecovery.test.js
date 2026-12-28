import assert from 'node:assert/strict';
import test from 'node:test';
import { invocationRecovery } from './invocationRecovery.ts';

test('task retries remain separate from model calls, including old runs', () => {
  assert.equal(invocationRecovery(), null);
  assert.equal(invocationRecovery({ attempts: [{ attempt: 1 }], invocations: [] }), null);
  const report = invocationRecovery({ attempts: [{ attempt: 1 }], invocations: [
    { attempt: 2, call: 1, reason: 'max_tokens_insufficient', action: 'increase_tokens',
      old_max_tokens: 512, new_max_tokens: 1024, status: 'recovered', elapsed_ms: 23.123 },
    { attempt: 2, call: 2, reason: 'rate_limited', action: 'retry_http', status: 'failed',
      backoff_seconds: 2, elapsed_ms: 2000, final_reason: 'timeout' },
    { attempt: 2, call: 3, reason: 'invalid_response', action: 'none', status: 'skipped',
      final_reason: 'retry_budget_exhausted', elapsed_ms: 0 },
  ] });
  assert.equal(report.summary, '1 recovered · 1 failed · 1 skipped · +2023.12 ms');
  assert.equal(report.rows[0].attempt, 2);
  assert.match(report.rows[0].details, /512 → 1024 tokens/);
  assert.match(report.rows[1].details, /2 s backoff · Timeout/);
  assert.match(report.rows[2].details, /Retry budget exhausted/);
});

test('unknown codes, free text and malformed measurements remain private', () => {
  const report = invocationRecovery({ invocations: [
    { attempt: 'secret', call: 1, reason: 'json_wrapped', action: 'clean_json', status: 'recovered',
      prompt: 'secret', answer: 'secret', final_reason: 'secret' },
    { attempt: 1, call: 'secret', reason: 'secret', action: 'secret', status: 'secret',
      backoff_seconds: 'secret', elapsed_ms: 'secret' },
  ] });
  assert.equal(report.summary, '1 recovered');
  assert.match(report.rows[0].details, /Extract JSON/);
  assert.doesNotMatch(JSON.stringify(report), /secret/);
});
