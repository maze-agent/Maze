import { Tag, Typography } from 'antd';
import type { FaultToleranceTrace } from '@/types/workflow';
import { invocationRecovery } from '@/utils/invocationRecovery';

export default function InvocationRecovery({ trace }: { trace?: FaultToleranceTrace }) {
  const report = invocationRecovery(trace);
  if (!report) return null;
  return (
    <details style={{ marginBottom: 12 }}>
      <summary style={{ cursor: 'pointer' }}>
        <Typography.Text strong>Invocation recovery</Typography.Text> · {report.summary}
      </summary>
      {report.rows.map((row, i) => (
        <div key={i} style={{ marginTop: 8 }}>
          <Tag color={row.status === 'recovered' ? 'green' : row.status === 'failed' ? 'red' : 'default'}>
            {row.status}
          </Tag>
          Attempt {row.attempt} · Call {row.call}
          <div>{row.details}</div>
        </div>
      ))}
    </details>
  );
}
