import { useLayoutEffect } from 'preact/hooks';

export interface LaunchResult {
  session_id: string;
}

export interface LaunchModalOptions {
  doc: Document;
  modal: {
    open(id: string): void;
    close(id: string, options?: { force?: boolean }): Promise<boolean>;
    register(id: string, hooks: { afterClose(): void }): void;
  };
  submit(): Promise<LaunchResult | undefined>;
  onOpen(): void;
  onClose(): void;
  onSuccess(session: LaunchResult): void;
  focusSession(id: string): void;
}

export function createLaunchModal(options: LaunchModalOptions) {
  const id = 'launchModal';
  const dialog = options.doc.getElementById(id);
  let inFlight = false;
  let destroyed = false;
  const isOpen = () => Boolean(dialog && !dialog.hidden);
  async function submit() {
    if (destroyed || !isOpen() || inFlight) return;
    inFlight = true;
    try {
      const session = await options.submit();
      if (!session || destroyed) return;
      options.onSuccess(session);
      await options.modal.close(id, { force: true });
      if (!destroyed) options.focusSession(session.session_id);
    } finally {
      inFlight = false;
    }
  }

  return {
    isOpen,
    open() {
      if (!dialog || !dialog.hidden || destroyed) return;
      options.modal.open(id);
      options.onOpen();
    },
    submit,
    bind() {
      const form = dialog?.querySelector<HTMLFormElement>('#launcherForm');
      const onSubmit = (event: Event) => {
        event.preventDefault();
        void submit();
      };
      const onKeyDown = (event: KeyboardEvent) => {
        if (event.defaultPrevented || event.isComposing || event.repeat || event.key !== 'Enter'
          || !(event.ctrlKey || event.metaKey) || event.altKey) return;
        event.preventDefault();
        form?.requestSubmit();
      };
      options.modal.register(id, { afterClose: options.onClose });
      form?.addEventListener('submit', onSubmit);
      dialog?.addEventListener('keydown', onKeyDown);
      return () => {
        destroyed = true;
        form?.removeEventListener('submit', onSubmit);
        dialog?.removeEventListener('keydown', onKeyDown);
        if (isOpen()) void options.modal.close(id, { force: true });
      };
    },
  };
}

/** The form stays in index.html while the legacy launcher owns its existing fields. */
export function LaunchModal({ controller }: { controller: ReturnType<typeof createLaunchModal> }) {
  useLayoutEffect(() => controller.bind(), [controller]);
  return null;
}
