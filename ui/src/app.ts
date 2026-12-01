import {
  App,
  applyDocumentTheme,
  applyHostStyleVariables,
} from '@modelcontextprotocol/ext-apps';

declare global {
  interface Window {
    __COLAB_ART__?: Record<string, string>;
    __FLOW_LOGO__?: string;
  }
}

type Session = {
  name: string; id: string; hardware: string; shape: string;
  variant: string; started_at: number; uptime_sec: number;
};
type Job = {
  id: string; title: string; status: string; prompt?: string; session_name?: string;
  created_at: number; updated_at: number; outputs?: string[]; error?: string;
};
type ProvisionRecord = {
  id: string; name: string; gpu: string; high_mem: boolean;
  status: string; error?: string; created_at: number; updated_at: number;
};
type AuthStatus = {
  colab_signed_in: boolean; colab_message: string;
  login_pending?: boolean; login_url?: string; login_error?: string;
  drive_connected: boolean; drive_used: string; drive_limit: string; drive_message: string;
};
type Snapshot = {
  version?: string;
  usage: { balance_cu: number | null; usage_rate: number | null; active_assignments: number | null };
  sessions: Session[];
  provisioning?: ProvisionRecord[];
  jobs: Job[];
  settings: { idle_shutdown_sec: number; notify_enabled?: boolean };
  auth?: AuthStatus;
  updated_at: number;
};

const GPU_OPTIONS = [
  { id: 'A100', title: 'A100', tag: '推荐', tagCls: 'rec', spec: '40GB 显存 · 83GB RAM', cost: '约 5.4~8.2 CU/hr · H3 流畅' },
  { id: 'L4', title: 'L4', tag: '性价比', tagCls: 'rec', spec: '24GB 显存 · 53GB RAM', cost: '约 1.7 CU/hr · 支持 FP8' },
  { id: 'G4', title: 'G4', tag: '旗舰', tagCls: '', spec: '96GB 显存 · Blackwell', cost: '约 8.7 CU/hr · 可跑 MAGI-2' },
  { id: 'H100', title: 'H100', tag: '极速', tagCls: '', spec: '80GB 显存 · Hopper', cost: '约 18.0 CU/hr · 极速推理' },
  { id: 'T4', title: 'T4', tag: '仅轻任务', tagCls: 'warn', spec: '15GB 显存 · Turing', cost: '约 1.2~1.9 CU/hr · 勿跑 H3' },
  { id: 'CPU', title: 'CPU', tag: '下模型', tagCls: '', spec: '纯 CPU · 240GB 磁盘', cost: '约 0.08 CU/hr · 省额度拉权重' },
];

const STATUS_LABEL: Record<string, string> = {
  queued: '排队中', provisioning: '开机中', running: '运行中', done: '已完成', failed: '失败',
  creating: '创建中', ready: '已就绪',
};

const $ = (id: string) => document.getElementById(id) as HTMLElement;

let snap: Snapshot | null = null;
let fetchedAt = 0;
let pollInflight = false;
let selectedGpu = 'A100';
let toastTimer: any = null;
const prevProvStatus = new Map<string, string>();

const app = new App({ name: 'Colab Compute Studio', version: '0.2.0' }, {});

function esc(s: string): string {
  return s.replace(/[&<>"]/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c] as string));
}

function fmtDur(sec: number): string {
  sec = Math.max(0, Math.floor(sec));
  const h = String(Math.floor(sec / 3600)).padStart(2, '0');
  const m = String(Math.floor((sec % 3600) / 60)).padStart(2, '0');
  const s = String(sec % 60).padStart(2, '0');
  return `${h}:${m}:${s}`;
}

function translateErr(raw?: string): string {
  if (!raw) return '';
  const low = raw.toLowerCase();
  if (low.includes('service unavailable') || low.includes('503')) {
    return '当前区域该型号 GPU 资源池已满（Service Unavailable），请稍后再试或切换其他型号';
  }
  if (low.includes('toomanyassignmentserror') || low.includes('too many assignments')) {
    return '已达到同时运行实例上限（TooManyAssignments），请先关闭闲置实例';
  }
  if (low.includes('failed_precondition') || low.includes('quota')) {
    return '账号配额或当前规格权限不足（FAILED_PRECONDITION），请检查 CU 余额或套餐权限';
  }
  if (low.includes('401') || low.includes('403') || low.includes('unauthorized') || low.includes('forbidden')) {
    return 'Colab 授权已失效或无权限访问该规格（401/403），请重新登录授权';
  }
  if (low.includes('429') || low.includes('too many requests')) {
    return '请求过于频繁触发限流（429 Too Many Requests），请稍后再试';
  }
  if (low.includes('timeout') || low.includes('deadline_exceeded')) {
    return '向 Colab 申请资源超时（DEADLINE_EXCEEDED），未产生计费';
  }
  return raw;
}

function showToast(msg: string, kind: '' | 'loading' | 'ok' | 'err' = '', autoHideMs = 0) {
  const bar = $('toastBar');
  if (toastTimer) { clearTimeout(toastTimer); toastTimer = null; }
  if (!msg) { bar.classList.add('hidden'); return; }
  bar.className = `toast-bar ${kind}`.trim();
  bar.innerHTML = kind === 'loading' ? `<span class="spinner"></span><span>${esc(msg)}</span>` : esc(msg);
  if (autoHideMs > 0) {
    toastTimer = setTimeout(() => bar.classList.add('hidden'), autoHideMs);
  }
}

function playChime(isError = false) {
  try {
    const AudioCtx = window.AudioContext || (window as any).webkitAudioContext;
    if (!AudioCtx) return;
    const ctx = new AudioCtx();
    const notes = isError ? [330, 247] : [523.25, 659.25, 783.99];
    notes.forEach((freq, i) => {
      const osc = ctx.createOscillator();
      const gain = ctx.createGain();
      osc.type = 'sine';
      osc.frequency.value = freq;
      const t0 = ctx.currentTime + i * 0.11;
      gain.gain.setValueAtTime(0.001, t0);
      gain.gain.exponentialRampToValueAtTime(0.08, t0 + 0.02);
      gain.gain.exponentialRampToValueAtTime(0.001, t0 + 0.25);
      osc.connect(gain);
      gain.connect(ctx.destination);
      osc.start(t0);
      osc.stop(t0 + 0.26);
    });
  } catch { /* ignore audio policy block */ }
}

function showAlert(msg: string, isError = false, withSound = true) {
  const banner = $('alertBanner');
  banner.className = `alert-banner ${isError ? 'err' : 'ok'}`;
  $('alertText').textContent = msg;
  if (withSound && (snap?.settings?.notify_enabled ?? true)) {
    playChime(isError);
  }
}

function renderGpuGrid() {
  $('selectedGpuLabel').textContent = selectedGpu;
  $('gpuGrid').innerHTML = GPU_OPTIONS.map((g) => `
    <button type="button" class="gpu-card ${g.id === selectedGpu ? 'selected' : ''}" data-gpu="${g.id}">
      <div class="gpu-card-top">
        <span class="gpu-name">${g.title}</span>
        <span class="gpu-tag ${g.tagCls}">${g.tag}</span>
      </div>
      <div class="gpu-spec">${g.spec}</div>
      <div class="gpu-cost">${g.cost}</div>
    </button>
  `).join('');
}

function render() {
  if (!snap) return;
  const u = snap.usage;
  const bal = u.balance_cu;
  const rate = u.usage_rate;
  $('balance').textContent = bal === null ? '--' : bal.toFixed(2);
  $('rate').textContent = rate === null ? '--' : rate.toFixed(2);
  $('active').textContent = String(snap.sessions.length);
  $('jobsCount').textContent = String(snap.jobs.length);
  $('updated').textContent = '同步于 ' + new Date(snap.updated_at * 1000).toLocaleTimeString();

  if (snap.version) $('verBadge').textContent = 'v' + snap.version;

  const auth = snap.auth;
  if (auth) {
    const drivePill = $('drivePill');
    drivePill.className = `pill-badge ${auth.drive_connected ? 'ok' : 'warn'}`;
    drivePill.textContent = auth.drive_connected
      ? `Drive ${auth.drive_used} / ${auth.drive_limit}`
      : 'Drive 未连接';

    const issues: string[] = [];
    if (!auth.colab_signed_in) {
      issues.push(`• Colab 未登录：${auth.colab_message}（请在对话中对 Agent 说“帮我登录 Colab CLI”）`);
    }
    if (!auth.drive_connected) {
      issues.push(`• Google 存储未连接：${auth.drive_message}（请在插件市场安装/登录官方 Google Drive 插件）`);
    }
    $('connBanner').classList.toggle('hidden', issues.length === 0);
    $('connList').innerHTML = issues.map((x) => `<div>${esc(x)}</div>`).join('');
    $('bannerLoginBtn').classList.toggle('hidden', auth.colab_signed_in);
    $('logoutBtn').classList.toggle('hidden', !auth.colab_signed_in);
    $('switchAccount').textContent = auth.colab_signed_in ? '切换账号' : '登录授权';
    ($('createSession') as HTMLButtonElement).disabled = !auth.colab_signed_in;

    const showLogin = Boolean(auth.login_pending);
    $('loginCard').classList.toggle('hidden', !showLogin);
    if (showLogin) {
      ($('authUrlInput') as HTMLInputElement).value = auth.login_url || '';
    }
    const errEl = $('loginErr');
    if (auth.login_error) {
      errEl.textContent = auth.login_error;
      errEl.classList.remove('hidden');
    } else {
      errEl.classList.add('hidden');
    }
  }

  const running = snap.sessions.length > 0 || (rate !== null && rate > 0);
  const pill = $('statusPill');
  pill.className = `pill-badge ${running ? 'warn' : 'ok'}`;
  $('statusText').textContent = running ? '计费运行中' : '零消耗待命';
  $('heroDesc').textContent = running
    ? `当前有 ${snap.sessions.length} 台实例运行中，实时速率 ${rate?.toFixed(2) ?? '--'} CU/hr。`
    : '当前未运行任何 GPU 实例，正在以 0.00 CU/hr 待命。';
  $('heroEst').textContent = bal !== null
    ? `A100 约 ${(bal / 6.5).toFixed(0)}h · L4 约 ${(bal / 1.7).toFixed(0)}h`
    : '--';

  const idleSec = snap.settings.idle_shutdown_sec;
  document.querySelectorAll('#idleSeg .seg-btn').forEach((el) => {
    el.classList.toggle('active', Number(el.getAttribute('data-idle')) === idleSec);
  });
  const notifyOn = snap.settings.notify_enabled ?? true;
  $('notifyToggle').textContent = notifyOn ? '🔔 提醒: 开' : '🔕 提醒: 关';

  const provListForEvt = snap.provisioning || [];
  for (const r of provListForEvt) {
    const prev = prevProvStatus.get(r.id);
    if (prev === 'creating' && r.status === 'ready') {
      showAlert(`✅ 实例 ${r.name} (${r.gpu}${r.high_mem ? ' + 高内存' : ''}) 已成功启动并开始计费！`, false, true);
    } else if (prev === 'creating' && r.status === 'failed') {
      showAlert(`❌ 实例 ${r.name} (${r.gpu}) 申请失败：${translateErr(r.error)}`, true, true);
    }
    prevProvStatus.set(r.id, r.status);
  }

  const elapsed = (Date.now() - fetchedAt) / 1000;
  $('sessionsList').innerHTML = snap.sessions.map((s) => `
    <div class="item-card">
      <div class="item-main">
        <div class="item-title">
          <span>${esc(s.name)}</span>
          <span class="badge running">${esc(s.hardware)}</span>
          <span class="badge">${esc(s.shape)} / ${esc(s.variant)}</span>
        </div>
        <div class="item-sub">实例 ID: ${esc(s.id)}</div>
      </div>
      <div class="item-right">
        <span class="mono-time">${fmtDur(s.uptime_sec + elapsed)}</span>
        <button type="button" data-stop="${esc(s.name)}" class="btn danger">立即关机</button>
      </div>
    </div>
  `).join('');
  $('idleCard').classList.toggle('hidden', snap.sessions.length > 0);

  const provList = snap.provisioning || [];
  $('provWrap').classList.toggle('hidden', provList.length === 0);
  const nowSec = Date.now() / 1000;
  $('provList').innerHTML = provList.slice().reverse().map((r) => {
    const end = r.status === 'creating' ? nowSec : r.updated_at;
    const cfg = `${esc(r.gpu)}${r.high_mem ? ' + 高内存' : ''}`;
    const desc = translateErr(r.error) || (r.status === 'creating' ? '正在向 Colab 申请资源...' : '创建成功，请查看上方活跃设备');
    const spin = r.status === 'creating' ? '<span class="spinner"></span>' : '';
    return `
      <div class="item-card">
        <div class="item-main">
          <div class="item-title">
            <span>${esc(r.name)}</span>
            <span class="badge">${cfg}</span>
            <span class="badge ${r.status}">${spin}${STATUS_LABEL[r.status] || r.status}</span>
          </div>
          <div class="item-sub">${esc(desc)}</div>
        </div>
        <div class="item-right">
          <span class="mono-time">${fmtDur(end - r.created_at)}</span>
          <button type="button" data-del-prov="${esc(r.id)}" class="btn btn-sm danger">删除</button>
        </div>
      </div>
    `;
  }).join('');

  $('jobsList').innerHTML = snap.jobs.slice().reverse().map((j) => {
    const end = ['done', 'failed'].includes(j.status) ? j.updated_at : nowSec;
    const sessTag = j.session_name ? `<span class="badge">${esc(j.session_name)}</span>` : '';
    const outs = (j.outputs || []).map((p) => `输出: ${esc(p)}`).join(' · ')
      || (j.error ? `错误: ${esc(j.error)}` : esc((j.prompt || '').slice(0, 60)));
    const spin = ['running', 'provisioning'].includes(j.status) ? '<span class="spinner"></span>' : '';
    return `
      <div class="item-card">
        <div class="item-main">
          <div class="item-title">
            <span>${esc(j.title)}</span>
            ${sessTag}
            <span class="badge ${j.status}">${spin}${STATUS_LABEL[j.status] || j.status}</span>
          </div>
          <div class="item-sub">${outs || '等待执行'}</div>
        </div>
        <div class="item-right">
          <span class="mono-time">${fmtDur(end - j.created_at)}</span>
        </div>
      </div>
    `;
  }).join('');
  $('noJobs').classList.toggle('hidden', snap.jobs.length > 0);
}

function extract(result: any): Snapshot | null {
  const sc = result?.structuredContent;
  const cand = sc?.usage ? sc : sc?.result?.usage ? sc.result : null;
  if (cand) return cand as Snapshot;
  const items: any[] = Array.isArray(result?.content) ? result.content : [];
  for (const it of items) {
    if (it?.type === 'text' && typeof it.text === 'string') {
      try {
        const parsed = JSON.parse(it.text);
        if (parsed?.usage) return parsed as Snapshot;
        if (parsed?.result?.usage) return parsed.result as Snapshot;
      } catch { /* ignore */ }
    }
  }
  return null;
}

function accept(result: any) {
  const data = extract(result);
  if (data) {
    snap = data;
    fetchedAt = Date.now();
    render();
  }
}

type CallOpts = {
  btn?: HTMLButtonElement | null;
  busyText?: string;
  notice?: string;
  doneMsg?: string;
  optimistic?: () => void;
};

async function call(name: string, args: Record<string, unknown> = {}, opts: CallOpts = {}) {
  if (opts.optimistic && snap) {
    opts.optimistic();
    render();
  }
  const btn = opts.btn || null;
  const origHtml = btn ? btn.innerHTML : '';
  if (btn) {
    btn.disabled = true;
    btn.classList.add('busy');
    if (opts.busyText) btn.innerHTML = `<span class="spinner"></span>${esc(opts.busyText)}`;
  }
  if (opts.notice) showToast(opts.notice, 'loading');
  try {
    const res = await app.callServerTool({ name, arguments: args });
    accept(res);
    if (opts.doneMsg) showToast(opts.doneMsg, 'ok', 1800);
    else if (opts.notice) showToast('');
  } catch (e: any) {
    showToast('请求失败：' + (e?.message || e), 'err', 4500);
  } finally {
    if (btn) {
      btn.disabled = false;
      btn.classList.remove('busy');
      btn.innerHTML = origHtml;
    }
  }
}

async function pollStatus() {
  if (pollInflight) return;
  pollInflight = true;
  try {
    const res = await app.callServerTool({ name: 'get_colab_status', arguments: {} });
    accept(res);
  } catch { /* silent background poll */ } finally {
    pollInflight = false;
  }
}

function initArt() {
  if (window.__FLOW_LOGO__) {
    $('brandLogo').innerHTML = `<img src="${window.__FLOW_LOGO__}" alt="Colab" />`;
  }
  const art = window.__COLAB_ART__ || {};
  if (art['hero-gpu']) $('heroBanner').style.backgroundImage = `url("${art['hero-gpu']}")`;
  if (art['card-idle']) $('idleArt').style.backgroundImage = `url("${art['card-idle']}")`;
  if (art['card-comfy']) $('comfyBanner').style.backgroundImage = `url("${art['card-comfy']}")`;
  if (art['card-gpu-grid']) $('guideBanner').style.backgroundImage = `url("${art['card-gpu-grid']}")`;
}

app.ontoolinput = () => showToast('正在同步 Colab 算力状态...');
app.ontoolresult = (result: any) => { accept(result); showToast(''); };
app.onhostcontextchanged = (ctx: any) => {
  if (ctx.theme) applyDocumentTheme(ctx.theme);
  if (ctx.styles?.variables) applyHostStyleVariables(ctx.styles.variables);
};

async function main() {
  initArt();
  renderGpuGrid();
  await app.connect();
  const ctx: any = app.getHostContext();
  if (ctx?.theme) applyDocumentTheme(ctx.theme);
  if (ctx?.styles?.variables) applyHostStyleVariables(ctx.styles.variables);

  document.querySelectorAll('.tab').forEach((tab) => {
    tab.addEventListener('click', () => {
      const target = tab.getAttribute('data-tab');
      document.querySelectorAll('.tab').forEach((t) => t.classList.toggle('active', t === tab));
      document.querySelectorAll('.panel').forEach((p) => p.classList.toggle('hidden', p.id !== `panel-${target}`));
    });
  });

  $('gpuGrid').addEventListener('click', (e) => {
    const btn = (e.target as HTMLElement).closest('[data-gpu]');
    if (btn) {
      selectedGpu = btn.getAttribute('data-gpu') || 'A100';
      renderGpuGrid();
    }
  });

  $('alertClose').addEventListener('click', () => $('alertBanner').classList.add('hidden'));
  $('notifyToggle').addEventListener('click', (e) => {
    const cur = snap?.settings?.notify_enabled ?? true;
    const next = !cur;
    call('get_colab_status', { notify_enabled: next }, {
      btn: e.currentTarget as HTMLButtonElement,
      optimistic: () => { if (snap) snap.settings.notify_enabled = next; },
      doneMsg: next ? '✓ 已开启桌面与声音提醒' : '✓ 已关闭提醒',
    });
  });
  $('testNotify').addEventListener('click', (e) => {
    playChime(false);
    showAlert('🔔 测试提醒：桌面气泡与控制台提示音工作正常！', false, false);
    call('get_colab_status', { test_notify: true }, {
      btn: e.currentTarget as HTMLButtonElement,
      busyText: '发送中...',
      doneMsg: '✓ 已发送系统桌面测试通知',
    });
  });
  $('switchAccount').addEventListener('click', (e) => {
    const signedIn = snap?.auth?.colab_signed_in;
    call('get_colab_status', { auth_action: signedIn ? 'switch_account' : 'start_login' }, {
      btn: e.currentTarget as HTMLButtonElement,
      busyText: '获取链接...',
      notice: '正在向 Google 获取 OAuth 授权链接，请稍候...',
      doneMsg: '✓ 请打开下方授权链接完成登录',
    });
  });
  $('bannerLoginBtn').addEventListener('click', (e) => {
    call('get_colab_status', { auth_action: 'start_login' }, {
      btn: e.currentTarget as HTMLButtonElement,
      busyText: '获取链接...',
      notice: '正在向 Google 获取 OAuth 授权链接，请稍候...',
      doneMsg: '✓ 请打开下方授权链接完成登录',
    });
  });
  $('logoutBtn').addEventListener('click', (e) => {
    call('get_colab_status', { auth_action: 'logout' }, {
      btn: e.currentTarget as HTMLButtonElement,
      busyText: '退出中...',
      notice: '正在清除本地 Colab 授权凭据...',
      doneMsg: '✓ 已退出当前 Colab 账号',
    });
  });
  $('openAuthUrl').addEventListener('click', () => {
    const url = ($('authUrlInput') as HTMLInputElement).value.trim();
    if (url) app.openLink({ url });
  });
  $('submitAuthCode').addEventListener('click', (e) => {
    const code = ($('authCodeInput') as HTMLInputElement).value.trim();
    if (!code) { showToast('请先粘贴 Google 返回的授权码', 'err', 3000); return; }
    call('get_colab_status', { auth_action: 'submit_code', auth_code: code }, {
      btn: e.currentTarget as HTMLButtonElement,
      busyText: '验证中...',
      notice: '正在校验授权码并同步新账号额度，请稍候...',
      doneMsg: '✓ 账号授权成功并已同步',
    });
  });
  $('cancelLoginBtn').addEventListener('click', (e) => {
    call('get_colab_status', { auth_action: 'cancel_login' }, {
      btn: e.currentTarget as HTMLButtonElement,
      busyText: '取消中...',
      doneMsg: '已取消登录',
    });
  });
  $('refresh').addEventListener('click', (e) => {
    call('get_colab_status', { force_sync: true }, {
      btn: e.currentTarget as HTMLButtonElement,
      busyText: '同步中...',
      notice: '正在向 Colab 服务器实时拉取最新额度与设备...',
      doneMsg: '✓ 已与 Colab 服务器完成同步',
    });
  });
  $('stopAll').addEventListener('click', (e) => {
    call('stop_colab_session', { session_name: '' }, {
      btn: e.currentTarget as HTMLButtonElement,
      busyText: '关机中...',
      notice: '正在向 Colab 发送全部实例关机指令，请等待回执...',
      doneMsg: '✓ 所有活跃实例已关闭',
    });
  });
  $('clearJobs').addEventListener('click', (e) => {
    call('get_colab_status', { clear_finished_jobs: true }, {
      btn: e.currentTarget as HTMLButtonElement,
      optimistic: () => {
        if (snap) snap.jobs = snap.jobs.filter((j) => !['done', 'failed'].includes(j.status));
      },
      doneMsg: '✓ 已清理完成/失败任务',
    });
  });

  $('idleSeg').addEventListener('click', (e) => {
    const btn = (e.target as HTMLElement).closest('[data-idle]') as HTMLButtonElement | null;
    if (btn) {
      const v = Number(btn.getAttribute('data-idle')) || 180;
      call('get_colab_status', { idle_timeout_sec: v }, {
        optimistic: () => { if (snap) snap.settings.idle_shutdown_sec = v; },
        doneMsg: `✓ 已设置空闲 ${v}s 自动关机`,
      });
    }
  });

  $('sessionsList').addEventListener('click', (e) => {
    const btn = (e.target as HTMLElement).closest('[data-stop]') as HTMLButtonElement | null;
    const name = btn?.getAttribute('data-stop');
    if (name && btn) {
      call('stop_colab_session', { session_name: name }, {
        btn,
        busyText: '关机中...',
        notice: `正在关闭实例 ${name}，等待 Colab 回执...`,
        doneMsg: `✓ 实例 ${name} 已关闭`,
      });
    }
  });

  $('createSession').addEventListener('click', (e) => {
    const name = ($('sName') as HTMLInputElement).value.trim();
    const high_mem = ($('sHighMem') as HTMLInputElement).checked;
    call('create_colab_session', { name, gpu: selectedGpu, high_mem }, {
      btn: e.currentTarget as HTMLButtonElement,
      busyText: '提交中...',
      notice: `已向后台提交 ${selectedGpu} 申请，正在排队分配资源...`,
      doneMsg: `✓ 已加入申请列表，完成后将自动通知`,
    });
  });

  $('provList').addEventListener('click', (e) => {
    const btn = (e.target as HTMLElement).closest('[data-del-prov]') as HTMLButtonElement | null;
    const id = btn?.getAttribute('data-del-prov');
    if (id && btn) {
      call('get_colab_status', { delete_provision_id: id }, {
        optimistic: () => {
          if (snap?.provisioning) snap.provisioning = snap.provisioning.filter((r) => r.id !== id);
        },
        doneMsg: '✓ 已删除记录',
      });
    }
  });

  document.querySelectorAll('[data-fill-wf]').forEach((chip) => {
    chip.addEventListener('click', () => {
      ($('jWorkflow') as HTMLInputElement).value = chip.getAttribute('data-fill-wf') || '';
    });
  });

  $('submit').addEventListener('click', (e) => {
    const title = ($('jTitle') as HTMLInputElement).value.trim() || '未命名任务';
    const workflow_path = ($('jWorkflow') as HTMLInputElement).value.trim();
    if (!workflow_path) { showToast('请先填写 API 工作流 JSON 的本地路径', 'err', 3000); return; }
    call('submit_comfyui_job', {
      title,
      workflow_path,
      prompt: ($('jPrompt') as HTMLTextAreaElement).value,
      gpu: ($('jGpu') as HTMLSelectElement).value,
    }, {
      btn: e.currentTarget as HTMLButtonElement,
      busyText: '入队中...',
      doneMsg: '✓ 已加入无头队列，后台自动调度执行',
    });
  });

  setInterval(render, 1000);
  setInterval(() => {
    const hasActive = (snap?.provisioning || []).some((p) => p.status === 'creating') || (snap?.sessions || []).length > 0;
    if (hasActive) pollStatus();
  }, 3000);
  setInterval(() => pollStatus(), 10000);
  pollStatus();
}

main();
