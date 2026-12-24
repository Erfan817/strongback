import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import {
  ApiError,
  SidecarClient,
  type EventStreamSubscription,
} from './api';
import type {
  Capabilities,
  DiagnosticSnapshot,
  EventRecord,
  RunSummary,
  RuntimeInfo,
} from './types';
import { rebuildRunState } from './runState';
import { Sidebar, type FeatureToggles } from './components/Sidebar';
import { CenterPanel } from './components/CenterPanel';
import { TracePanel } from './components/TracePanel';

function errorText(err: unknown): string {
  if (err instanceof ApiError) return err.message;
  if (err instanceof Error) return err.message;
  return String(err);
}

function upsertBySeq(list: EventRecord[], incoming: EventRecord[]): EventRecord[] {
  if (incoming.length === 0) return list;
  const map = new Map<number, EventRecord>();
  for (const ev of list) map.set(ev.seq, ev);
  for (const ev of incoming) map.set(ev.seq, ev);
  return [...map.values()].sort((a, b) => a.seq - b.seq);
}

export default function App(): React.JSX.Element {
  const [runtime, setRuntime] = useState<RuntimeInfo | null>(null);
  const [capabilities, setCapabilities] = useState<Capabilities | null>(null);
  const [runs, setRuns] = useState<RunSummary[]>([]);
  const [workspace, setWorkspace] = useState('');
  const [selectedRunId, setSelectedRunId] = useState<string | null>(null);
  const [events, setEvents] = useState<EventRecord[]>([]);
  const [diagnostic, setDiagnostic] = useState<DiagnosticSnapshot | null>(null);
  const [offlineReplay, setOfflineReplay] = useState(false);
  const [replayRequested, setReplayRequested] = useState(false);
  const [selectedSeq, setSelectedSeq] = useState<number | null>(null);
  const [streamNotice, setStreamNotice] = useState<string | null>(null);
  const [banner, setBanner] = useState<string | null>(null);
  const [toggles, setToggles] = useState<FeatureToggles>({
    skills: true,
    knowledge: true,
    mcp: true,
    requireApproval: true,
  });

  const client = useMemo<SidecarClient | null>(() => {
    if (!runtime?.baseUrl || !runtime.token) return null;
    return new SidecarClient(runtime.baseUrl, runtime.token);
  }, [runtime]);

  const selectedRunRef = useRef<string | null>(null);
  selectedRunRef.current = selectedRunId;

  // 1. 读取主进程注入的运行时配置，并订阅 Sidecar 状态变化
  useEffect(() => {
    let cancelled = false;
    const load = async (): Promise<void> => {
      try {
        const info = await window.strongbackHost.getRuntimeConfig();
        if (!cancelled) setRuntime(info);
      } catch (err) {
        if (!cancelled) setBanner(`获取运行时配置失败：${errorText(err)}`);
      }
    };
    void load();
    const unsubscribe = window.strongbackHost.onSidecarStatus((status) => {
      setRuntime((prev) => (prev ? { ...prev, sidecar: status } : prev));
      void load();
    });
    void window.strongbackHost
      .getDefaultWorkspace()
      .then((dir) => {
        if (!cancelled) setWorkspace((prev) => prev || dir);
      })
      .catch(() => undefined);
    return () => {
      cancelled = true;
      unsubscribe();
    };
  }, []);

  // 2. Sidecar 就绪后加载能力清单与历史 Runs
  const refreshCapabilitiesAndRuns = useCallback(async (): Promise<void> => {
    if (!client) return;
    try {
      const [caps, runsRes] = await Promise.all([client.capabilities(), client.listRuns()]);
      setCapabilities(caps);
      setRuns(runsRes.runs);
      setBanner(null);
    } catch (err) {
      setBanner(`加载 Sidecar 能力失败：${errorText(err)}`);
    }
  }, [client]);

  useEffect(() => {
    if (client) void refreshCapabilitiesAndRuns();
  }, [client, refreshCapabilitiesAndRuns]);

  // 3. 切换 Run：先拉取离线 Replay 快照，再订阅实时 SSE（终端状态无需订阅）
  useEffect(() => {
    setEvents([]);
    setDiagnostic(null);
    setOfflineReplay(false);
    setSelectedSeq(null);
    setStreamNotice(null);
    if (!client || !selectedRunId) return;

    let disposed = false;
    let subscription: EventStreamSubscription | null = null;
    let refreshingDiagnostic = false;
    let diagnosticRefreshPending = false;
    const refreshDiagnostic = async (): Promise<void> => {
      diagnosticRefreshPending = true;
      if (refreshingDiagnostic) return;
      refreshingDiagnostic = true;
      try {
        while (diagnosticRefreshPending && !disposed) {
          diagnosticRefreshPending = false;
          const replay = await client.replayRun(selectedRunId);
          if (!disposed && replay.ok) setDiagnostic(replay.diagnostic ?? null);
        }
      } catch (err) {
        if (!disposed) setStreamNotice(`调查报告刷新失败：${errorText(err)}`);
      } finally {
        refreshingDiagnostic = false;
      }
    };

    const load = async (): Promise<void> => {
      try {
        const replay = await client.replayRun(selectedRunId);
        if (disposed) return;
        if (!replay.ok) {
          // 损坏的 Run 无法进入实时流：切换为离线展示并暴露结构化错误
          setOfflineReplay(true);
          setStreamNotice(`无法加载该 Run：${replay.error ?? 'unknown'}`);
          return;
        }
        const snapshot = replay.events ?? [];
        setEvents(snapshot);
        setDiagnostic(replay.diagnostic ?? null);
        const lastSeq = snapshot.length > 0 ? snapshot[snapshot.length - 1].seq : 0;
        const status = replay.state?.status ?? '';
        if (replayRequested) {
          setOfflineReplay(true);
          setStreamNotice('OFFLINE REPLAY · 0 API CALLS');
          return;
        }
        if (status === 'PASS' || status === 'FAIL' || status === 'CORRUPT') {
          setOfflineReplay(true);
          setStreamNotice(
            status === 'CORRUPT'
              ? '该 Run 的 events.jsonl 损坏，仅能展示已解析内容。'
              : '该 Run 已进入终态，当前展示离线回放。',
          );
          return;
        }
        // 非终态：快照仅作初始水合，随后进入实时 SSE 模式（审批条需保持可交互）
        setOfflineReplay(false);
        subscription = client.subscribeEvents(selectedRunId, lastSeq, {
          onEvent: (ev) => {
            if (disposed) return;
            setOfflineReplay(false);
            setStreamNotice(null);
            setEvents((prev) => upsertBySeq(prev, [ev]));
            if (/^(incident|evidence|timeline|hypothesis|diagnosis|remediation|validation)\//.test(ev.kind)) {
              void refreshDiagnostic();
            }
          },
          onDone: () => {
            if (disposed) return;
            setOfflineReplay(true);
            setStreamNotice('事件流结束（终态）。');
            void refreshCapabilitiesAndRuns();
            void refreshDiagnostic();
          },
          onError: (message) => {
            if (!disposed) setStreamNotice(message);
          },
        });
      } catch (err) {
        if (!disposed) {
          // 日志损坏或服务端拒绝加载时降级为离线提示，不阻塞界面与其它 Run
          setOfflineReplay(true);
          setStreamNotice(`无法加载该 Run：${errorText(err)}`);
        }
      }
    };
    void load();

    return () => {
      disposed = true;
      subscription?.close();
    };
  }, [client, selectedRunId, refreshCapabilitiesAndRuns, replayRequested]);

  const runState = useMemo(
    () => (selectedRunId ? rebuildRunState(selectedRunId, events) : null),
    [selectedRunId, events],
  );

  const injectedSkills = useMemo(() => {
    const map: Record<string, string[]> = {};
    for (const skill of capabilities?.skills ?? []) {
      for (const stage of skill.stages) {
        map[stage] = [...(map[stage] ?? []), skill.name];
      }
    }
    return map;
  }, [capabilities]);

  const handlePickWorkspace = async (): Promise<void> => {
    try {
      const dir = await window.strongbackHost.pickWorkspaceDirectory();
      if (dir) setWorkspace(dir);
    } catch (err) {
      setBanner(`选择目录失败：${errorText(err)}`);
    }
  };

  const handleCreateTask = async (task: string): Promise<void> => {
    if (!client) return;
    const runId = `run_${Date.now()}`;
    try {
      const res = await client.createRun({
        run_id: runId,
        task,
        workspace,
        features: {
          skills: toggles.skills,
          knowledge: toggles.knowledge,
          mcp: toggles.mcp,
          require_approval: toggles.requireApproval,
        },
      });
      if (!res.ok) {
        setBanner(`创建任务失败：${res.error ?? 'unknown'}`);
        return;
      }
      await refreshCapabilitiesAndRuns();
      setReplayRequested(false);
      setSelectedRunId(runId);
    } catch (err) {
      setBanner(`创建任务失败：${errorText(err)}`);
    }
  };

  const handleResumeRun = async (runId: string): Promise<void> => {
    if (!client) return;
    try {
      const res = await client.resumeRun(runId);
      if (!res.ok) {
        setBanner(`Resume 失败：${res.error ?? 'unknown'}`);
        return;
      }
      await refreshCapabilitiesAndRuns();
      setReplayRequested(false);
      if (selectedRunId === runId) {
        // 触发重新订阅：通过先清空再选回实现
        setSelectedRunId(null);
        setTimeout(() => setSelectedRunId(runId), 0);
      } else {
        setSelectedRunId(runId);
      }
    } catch (err) {
      setBanner(`Resume 失败：${errorText(err)}`);
    }
  };

  const handleDecideApproval = async (approved: boolean, reason: string): Promise<void> => {
    if (!client || !selectedRunId || !runState?.pendingApproval) return;
    try {
      const res = await client.approveRun(selectedRunId, {
        approval_id: runState.pendingApproval.approval_id,
        approved,
        reason,
      });
      if (!res.ok) {
        setBanner(`提交审批失败：${res.error ?? 'unknown'}`);
      }
    } catch (err) {
      setBanner(`提交审批失败：${errorText(err)}`);
    }
  };

  const handleOpenReplay = (): void => {
    // 让订阅 effect 清理 SSE 和执行中的投影刷新，再加载固定离线快照。
    setReplayRequested(true);
  };

  const handleBackToLive = (): void => {
    setReplayRequested(false);
    if (!selectedRunId) return;
    const id = selectedRunId;
    setSelectedRunId(null);
    setTimeout(() => setSelectedRunId(id), 0);
  };

  const sidecarState = runtime?.sidecar.state ?? 'starting';
  const ready = sidecarState === 'ready' && client !== null;

  return (
    <div className="app-shell">
      <header className="topbar">
        <div className="brand">
          <span className="brand-mark">SB</span>
          <span className="brand-name">Strongback</span>
          <span className="brand-version">v{runtime?.version ?? '0.1.0'}</span>
        </div>
        <div className="topbar-workspace" title={workspace}>
          Workspace: <strong>{workspace || '未选择'}</strong>
        </div>
        <div className={`sidecar-indicator sidecar-${sidecarState}`}>
          <span className="dot" />
          Sidecar: {sidecarState}
          {runtime?.sidecar.port ? ` :${runtime.sidecar.port}` : ''}
        </div>
        <div className="topbar-capabilities">
          {capabilities && (
            <>
              <span>Skills {capabilities.skills.length}</span>
              <span>KB {capabilities.knowledge.documents}</span>
            </>
          )}
        </div>
      </header>

      {banner && (
        <div className="global-banner" role="alert">
          <span>{banner}</span>
          <button type="button" className="link-button" onClick={() => setBanner(null)}>
            关闭
          </button>
        </div>
      )}
      {runtime?.sidecar.error && (
        <div className="global-banner" role="alert">
          <span>Sidecar 启动失败：{runtime.sidecar.error}</span>
        </div>
      )}
      {streamNotice && <div className="stream-notice">{streamNotice}</div>}

      <div className="workspace-grid">
        <Sidebar
          workspace={workspace}
          onPickWorkspace={() => void handlePickWorkspace()}
          capabilities={capabilities}
          runs={runs}
          selectedRunId={selectedRunId}
          onSelectRun={(id) => {
            setBanner(null);
            setReplayRequested(false);
            setSelectedRunId(id);
          }}
          onResumeRun={(id) => void handleResumeRun(id)}
          onCreateTask={handleCreateTask}
          onCreateInvestigation={async (files) => {
            if (!client) return;
            const runId = `investigation_${Date.now()}`;
            try {
              const response = await client.createInvestigation({ run_id: runId, workspace, ...files });
              if (!response.ok) {
                setBanner(`创建调查失败：${response.error ?? 'unknown'}`);
                return;
              }
              await refreshCapabilitiesAndRuns();
              setReplayRequested(false);
              setSelectedRunId(runId);
            } catch (err) {
              setBanner(`创建调查失败：${errorText(err)}`);
            }
          }}
          toggles={toggles}
          onToggle={(key, value) => setToggles((prev) => ({ ...prev, [key]: value }))}
          busy={!ready}
        />
        <CenterPanel
          runId={selectedRunId}
          state={runState}
          events={events}
          diagnostic={diagnostic}
          onSelectEvidence={(evidenceId) => {
            const event = events.find((item) => {
              if (item.kind !== 'evidence/result') return false;
              const observation = item.payload.observation;
              if (typeof observation !== 'object' || observation === null || !('evidence' in observation)) return false;
              const evidence = observation.evidence;
              return Array.isArray(evidence) && evidence.some((entry: unknown) =>
                typeof entry === 'object' && entry !== null && 'evidence_id' in entry && entry.evidence_id === evidenceId,
              );
            });
            if (event) setSelectedSeq(event.seq);
          }}
          offlineReplay={offlineReplay}
          onDecideApproval={handleDecideApproval}
          onBackToLive={handleBackToLive}
          onOpenReplay={() => void handleOpenReplay()}
        />
        <TracePanel
          events={events}
          selectedSeq={selectedSeq}
          onSelectSeq={setSelectedSeq}
          offlineReplay={offlineReplay}
          injectedSkills={injectedSkills}
        />
      </div>
    </div>
  );
}
