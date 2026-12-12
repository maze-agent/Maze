import { useState } from 'react';
import { Button, message, Popconfirm, Space, Typography } from 'antd';
import { PlayCircleOutlined } from '@ant-design/icons';
import { api } from '@/api/client';
import type { UnifiedRunSnapshot } from '@/types/workflow';

export function RunRerun({ run, onSubmitted }: {
  run: UnifiedRunSnapshot;
  onSubmitted: (runId: string) => void;
}) {
  const [busy, setBusy] = useState(false);
  if (run.kind !== 'static' || !(run.metadata?.app_spec || run.metadata?.dag_spec)) return null;
  async function submit() {
    setBusy(true);
    try {
      const result = await api.retryRun(run.run_id);
      message.success('Workflow submitted');
      onSubmitted(result.runId);
    } catch (error: any) {
      message.error(error.response?.data?.error || 'Failed to rerun workflow');
    } finally {
      setBusy(false);
    }
  }
  return <Popconfirm
    title="Rerun the entire workflow?"
    description="Every task runs again with the saved parameters and current workspace files."
    onConfirm={submit}
    okText="Rerun"
    disabled={busy}
  >
    <Button loading={busy} icon={<PlayCircleOutlined />}>Rerun workflow</Button>
  </Popconfirm>;
}

export function RunLineage({ run, onSelect }: {
  run: UnifiedRunSnapshot;
  onSelect?: (runId: string) => void;
}) {
  const parent = run.metadata?.retried_from_run_id;
  const children = run.retried_by_run_ids || [];
  const reference = (id: string) => onSelect
    ? <Button key={id} type="link" size="small" title={id} onClick={() => onSelect(id)}>{id.slice(0, 8)}</Button>
    : <Typography.Text key={id} code>{id}</Typography.Text>;
  return <Space wrap>
    {typeof parent === 'string' && <span>Rerun of {reference(parent)}</span>}
    {children.length > 0 && <span>Reruns {children.map(reference)}</span>}
  </Space>;
}
