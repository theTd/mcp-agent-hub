// The bundled surface reports a themed paint to the shell before console handoff.
(function () {
  'use strict';
  const invoke = (cmd, args) => window.__TAURI_INTERNALS__.invoke(cmd, args || {});
  const $ = (id) => document.getElementById(id);
  const painted = () => new Promise((resolve) =>
    requestAnimationFrame(() => requestAnimationFrame(resolve)));
  const stylesLoaded = document.readyState === 'complete'
    ? Promise.resolve()
    : new Promise((resolve) => window.addEventListener('load', resolve, { once: true }));
  let view;
  let busy = false;
  let refreshing = false;
  let ipcError = '';
  let appliedTheme;
  let paintedSurface;

  function render(next) {
    view = next;
    if (view.theme_preference !== appliedTheme) {
      appliedTheme = view.theme_preference;
      window.__hubSetSplashThemePref(appliedTheme);
    }
    const recovery = view.surface === 'webview_recovery';
    const error = view.phase === 'error';
    $('starting').hidden = error;
    $('error').hidden = !error;
    if (error) {
      $('error-heading').textContent = recovery ? '控制台窗口恢复失败' : 'Hub 未能启动';
      $('error-message').textContent = ipcError || view.message || '';
      $('log-detail').hidden = recovery;
      $('log-path').textContent = view.log_path || '';
      const tail = recovery ? '' : view.log_tail || '';
      $('log-section').hidden = tail.length === 0;
      if ($('error-log').textContent !== tail) {
        $('error-log').textContent = tail;
        $('error-log').scrollTop = $('error-log').scrollHeight;
      }
      $('retry').textContent = recovery ? '重试恢复控制台窗口' : '重试';
      $('retry').disabled = busy;
      $('recover').hidden = recovery || !view.can_recover;
      $('recover').disabled = busy;
      $('open-logs').hidden = recovery || !view.can_open_logs;
      $('open-logs').disabled = busy;
      $('recovery-detail').hidden = !view.recovery_detail;
      $('recovery-detail').textContent = view.recovery_detail || '';
    } else {
      ipcError = '';
      $('starting-message').textContent = recovery ? '正在恢复控制台窗口…' : view.message;
      $('starting-detail').textContent = recovery ? 'Hub 与会话不受影响' : view.detail;
      const progress = view.progress;
      $('progress').hidden = !progress;
      $('spinner').hidden = Boolean(progress);
      if (progress) {
        const done = Math.min(progress.total, Math.max(0, progress.done));
        $('progress').setAttribute('aria-valuemax', progress.total);
        $('progress').setAttribute('aria-valuenow', done);
        $('progress-fill').style.width = progress.total > 0 ? (done / progress.total * 100) + '%' : '0%';
      }
    }
  }

  async function refresh() {
    if (refreshing) return;
    refreshing = true;
    try {
      const next = await invoke('splash_state');
      const generation = window.__HUB_WINDOW_GENERATION__;
      if (next.window_generation !== generation) return;
      render(next);
      const surface = [next.recovery_attempt, next.surface, next.phase, next.theme_preference].join('/');
      if (paintedSurface !== surface) {
        await stylesLoaded;
        await painted();
      }
      if (paintedSurface !== surface || next.phase !== 'error') {
        await invoke('splash_surface_ready', {
          window_generation: generation,
          recovery_attempt: next.recovery_attempt
        });
        paintedSurface = surface;
      }
    } catch (_) {
      // The next poll retries if the current document still owns this surface.
    } finally {
      refreshing = false;
    }
  }

  async function action(command) {
    if (!view || busy) return;
    busy = true;
    ipcError = '';
    render(view);
    try {
      await invoke(command);
    } catch (error) {
      ipcError = (error && error.message) || String(error);
    } finally {
      busy = false;
      render(view);
      void refresh();
    }
  }

  $('retry').addEventListener('click', () =>
    action(view && view.surface === 'webview_recovery' ? 'retry_webview' : 'retry_hub'));
  $('recover').addEventListener('click', () => action('recover_hub'));
  $('open-logs').addEventListener('click', () => action('open_logs'));

  void refresh();
  setInterval(refresh, 700);
})();
