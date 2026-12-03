import type { Subprocess } from "bun";
import { constants } from "node:fs";
import { chmod, lstat, mkdir, open, readFile, rename, unlink } from "node:fs/promises";
import { homedir } from "node:os";
import { dirname, isAbsolute, join, relative, resolve, sep } from "node:path";
import { randomUUID } from "node:crypto";

export const MAIL_NOTIFICATION_METHOD = "notifications/quarterdeck/mail";

const CUSTOM_MESSAGE_TYPE = "quarterdeck.mail";
const CURSOR_FILE = "wake.cursor";
const LOCK_FILE = "wake-poller.lock";
const MAX_BATCH_MESSAGES = 1_000;
const PAGE_MESSAGES = 100;
const PAGE_BYTES = 192 * 1024;
const MAX_LINE_BYTES = 64 * 1024;
const SEEN_MESSAGE_IDS = 2_048;
const RECONCILE_INTERVAL_MS = 10 * 60 * 1_000;
const NOTICE_INTERVAL_MS = 120_000;
const MAX_PENDING_IDS = 1000;
const ROUTINE_WINDOW_MS = 60_000;
const UNACKED_READ_TIMEOUT_MS = 30_000;
const CAPTAIN_SENDER = "captain";
const URGENT_SUBJECT_WORD = /^\s*(?:BLOCKED|HOLD|STOP|URGENT)/i;
const LETTER = /^\p{L}/u;
const UNREADABLE_NOTICE_INTERVAL_MS = 10 * 60 * 1_000;
const STALLED_AFTER_MS = 30 * 60 * 1_000;
const STALLED_NOTICE_INTERVAL_MS = 60 * 60 * 1_000;
const HOLDER_BUSY_EXIT = 75;
const OWED_TIMEOUT_MS = 45_000;
const MAX_OWED_ENTRIES = 1_000;
const MAX_OWED_BYTES = 256 * 1024;
const MAX_OWED_LINE_BYTES = 8 * 1024;
const OWED_SENT = /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})$/;
const READ_AND_ACK = "Read it as data with qd_wait or `qd wait`, then acknowledge it with qd_ack or `qd ack <id>`.";
const UNREADABLE_NOTICE = "Quarterdeck: mail the wake cannot read; read it with qd_wait or `qd wait`, then acknowledge it with qd_ack or `qd ack <id>`.";
const STALLED_NOTICE = "Quarterdeck: the wake has not reached mail for 30 minutes; check with qd_wait or `qd wait`.";
const LOCK_FAILED_NOTICE = "Quarterdeck: this session is not watching mail because the wake could not take its poller lock. See the wake extension's INSTALL.md.";
const REPLY_HINT = "Reply with qd_chat or `qd chat`; qd_owed or `qd owed` lists them.";
const CONTAINED_LINE = "Quarterdeck wake add-on: an internal error was contained.\n";
const WAKE_HEALTH_MESSAGE_TYPE = "quarterdeck.wake-health";
const LAUNCH_LINE_FILE = "launch-line";
const MAX_LAUNCH_LINE_BYTES = 2_048;
const STICKY_BIT = 0o1000;
const WAKE_ABSENT_REMINDER = "[Quarterdeck] Mail wake is not running. At the next authorized start, use: ";
const WAKE_ABSENT_NO_LINE_REMINDER = "[Quarterdeck] Mail wake is not running, and this seat has no approved launch line on file. Ask your lead or whoever runs your agents for it; do not start a second mail waiter.";

export interface QuarterdeckConfig {
  botConfigPath: string;
  cursorRoot: string;
  homeFolder: string;
  mcpServer: string;
  qdExecutable: string;
  launchLinePath?: string;
  waitTimeoutSeconds: 300;
}

export interface RetryPolicy {
  initialMs: number;
  maximumMs: number;
  successMs?: number;
}

export interface ExtensionContext {
  setTimeout(callback: () => void, delay: number): unknown;
  clearTimer(handle: unknown): void;
  agent?: { kind: "main" | "sub" };
  hasPendingMessages?(): boolean;
}

export interface ExtensionApi {
  on(name: string, handler: (event: unknown, context: ExtensionContext) => unknown): void;
  sendMessage(
    message: { customType: string; content: string; display: boolean },
    options: { deliverAs: "aside"; triggerTurn: true },
  ): void;
  sendMessageWithReceipt?(
    message: Parameters<ExtensionApi["sendMessage"]>[0],
    options: Parameters<ExtensionApi["sendMessage"]>[1],
  ): Promise<{ admitted: boolean }>;
}

export interface QuarterdeckExtensionOptions {
  config?: QuarterdeckConfig;
  retry?: RetryPolicy;
  pythonExecutable?: string;
  lockHolderPath?: string;
  reconcileIntervalMs?: number;
  owedTimeoutMs?: number;
  inspectFolder?: FolderInspector;
  routineWindowMs?: number;
  unackedReadTimeoutMs?: number;
  pruneBeforeNotice?: boolean;
}

type MailMessage = {
  id: string;
  sender: string;
  subject: string;
};

type MailClass = "urgent" | "routine";

type WaitPage = {
  messages: MailMessage[];
  more: boolean;
};

type OwedEntry = {
  id: string;
  sent: string;
};

type McpNotification = {
  server: string;
  method: string;
  params: unknown;
};

type WakeRecord = {
  remindedAt?: number;
  wokenAt: number;
};

type WakeMessage = Parameters<ExtensionApi["sendMessage"]>[0];

type WakeHealth = "running" | "backoff" | "stalled" | "peer" | "lock-failed" | "lease-lost";

type FolderInfo = { isDirectory(): boolean; mode: number; uid: number };

type FolderInspector = (path: string) => Promise<FolderInfo>;

const DEFAULT_RETRY: RetryPolicy = {
  initialMs: 1_000,
  maximumMs: 60_000,
  successMs: 250,
};

export function createQuarterdeckExtension(options: QuarterdeckExtensionOptions = {}) {
  return (pi: ExtensionApi) => {
    const config = options.config ?? configFromEnvironment();
    const retry = normalizeRetry(options.retry ?? DEFAULT_RETRY);
    const reconcileIntervalMs = normalizeReconcileInterval(options.reconcileIntervalMs ?? RECONCILE_INTERVAL_MS);
    const owedTimeoutMs = normalizeOwedTimeout(options.owedTimeoutMs ?? OWED_TIMEOUT_MS);
    const routineWindowMs = normalizeRoutineWindow(options.routineWindowMs ?? ROUTINE_WINDOW_MS);
    const unackedReadTimeoutMs = normalizeUnackedReadTimeout(options.unackedReadTimeoutMs ?? UNACKED_READ_TIMEOUT_MS);
    const pruneBeforeNotice = options.pruneBeforeNotice ?? true;
    const pythonExecutable = options.pythonExecutable ?? process.env.QUARTERDECK_PYTHON ?? "python3";
    const lockHolderPath = options.lockHolderPath ?? join(import.meta.dir, "lock-holder.py");
    const inspectFolder = options.inspectFolder ?? lstat;
    let session: WakeSession | undefined;
    let subagent = false;
    const pendingNotifications = new Map<string, MailClass>();
    let containedReported = false;
    let noSettings = false;
    let noSettingsReminded = false;
    const contain = (handler: (event: unknown, context: ExtensionContext) => Promise<void>) =>
      async (event: unknown, context: ExtensionContext) => {
        try {
          await handler(event, context);
        } catch {
          if (containedReported) return;
          containedReported = true;
          try {
            process.stderr.write(CONTAINED_LINE);
          } catch {
          }
        }
      };

    const remindNoSettings = async () => {
      if (!noSettings || noSettingsReminded) return;
      noSettingsReminded = true;
      let admitted = false;
      try {
        const message = await reminderMessage(config.launchLinePath, config.homeFolder, inspectFolder);
        admitted = noSettings && !session && await sendWake(pi, message);
      } finally {
        noSettingsReminded = admitted;
      }
    };

    const checkWakeHealth = async (newContext: boolean) => {
      if (newContext) noSettingsReminded = false;
      if (session) await session.remindIfAbsent(newContext);
      else await remindNoSettings();
    };

    pi.on("mcp_notification", contain(async (event, context) => {
      if (subagent || context.agent?.kind === "sub") return;
      const notification = parseNotification(event);
      if (!notification || notification.server !== config.mcpServer || notification.method !== MAIL_NOTIFICATION_METHOD) return;
      const messages = parseNotificationMessages(notification.params);
      if (messages.length === 0) return;
      if (!session) {
        for (const message of messages) {
          if (!retainFreshMail(pendingNotifications, message)) break;
        }
        return;
      }
      await session.deliver(messages).catch(() => undefined);
    }));

    pi.on("session_start", contain(async (_event, context) => {
      containedReported = false;
      subagent = context.agent?.kind === "sub";
      if (subagent) {
        pendingNotifications.clear();
        return;
      }
      if (session) return;
      let bot: string;
      try {
        bot = await readConfiguredBot(config.botConfigPath);
      } catch (error) {
        noSettings = true;
        await checkWakeHealth(false);
        throw error;
      }
      noSettings = false;
      noSettingsReminded = false;
      const botDirectory = join(config.cursorRoot, bot);
      await ensurePrivateDirectory(botDirectory);
      const cursorStore = new CursorStore(join(botDirectory, CURSOR_FILE));
      const lockTarget = {
        pythonExecutable,
        holderPath: lockHolderPath,
        lockPath: join(botDirectory, LOCK_FILE),
      };
      const acquired = await PollerLease.acquire(lockTarget);
      const lease = acquired.kind === "lease" ? acquired.lease : undefined;
      const lockFailed = acquired.kind === "failed";
      if (acquired.kind === "held") pendingNotifications.clear();
      const launchLinePath = config.launchLinePath ?? join(botDirectory, LAUNCH_LINE_FILE);
      const current = new WakeSession({ config, context, cursorStore, lease, lockFailed, lockTarget, launchLinePath, inspectFolder, pi, reconcileIntervalMs, owedTimeoutMs, retry, routineWindowMs, unackedReadTimeoutMs, pruneBeforeNotice, pendingIds: pendingNotifications });
      session = current;
      try {
        await current.start();
        await current.deliver([]).catch(() => undefined);
        await current.remindIfAbsent();
      } catch (error) {
        session = undefined;
        await current.stop();
        throw error;
      }
    }));

    pi.on("agent_activity_state", contain(async (event, context) => {
      if (subagent || context.agent?.kind === "sub") return;
      if (!isCompletedRun(event) || context.hasPendingMessages?.()) return;
      await session?.nudge();
    }));

    pi.on("session_ready", contain(async (_event, context) => {
      if (subagent || context.agent?.kind === "sub") return;
      await checkWakeHealth(false);
    }));

    pi.on("session_compact", contain(async (_event, context) => {
      if (subagent || context.agent?.kind === "sub") return;
      await checkWakeHealth(true);
    }));

    pi.on("session_shutdown", contain(async () => {
      const current = session;
      session = undefined;
      noSettings = false;
      noSettingsReminded = false;
      await current?.stop();
    }));
  };
}

class WakeSession {
  private backoffMs: number;
  private cursor: string | undefined;
  private deliveryTail: Promise<void> = Promise.resolve();
  private readonly seenOrder: string[] = [];
  private readonly wakeRecords = new Map<string, WakeRecord>();
  private readonly pendingFresh: Map<string, MailClass>;
  private readonly pendingReminders = new Set<string>();
  private readonly pendingOwed = new Set<string>();
  private readonly owedNoticedAt = new Map<string, number>();
  private owedTail: Promise<unknown> = Promise.resolve();
  private pendingCursor: string | undefined;
  private lastNoticeAt = Number.NEGATIVE_INFINITY;
  private noticeTimer: unknown;
  private windowTimer: unknown;
  private windowElapsed = false;
  private freshRetryTimer: unknown;
  private nextFreshRetryAt = Number.NEGATIVE_INFINITY;
  private pollPaused = false;
  private refusalBackoffMs: number;
  private nextReconcileAt = 0;
  private reconcileBackoffMs: number;
  private lastWaitSuccessAt = 0;
  private lastStalledAt = Number.NEGATIVE_INFINITY;
  private lastUnreadableAt = Number.NEGATIVE_INFINITY;
  private unreadablePending = false;
  private stalledPending = false;
  private lease: PollerLease | undefined;
  private lockFailed: boolean;
  private lockFailedPending: boolean;
  private reminderDue = false;
  private reminderSent = false;
  private stopped = false;
  private pollerLost = false;
  private timer: unknown;
  private waiter: QdCliWaiter | undefined;
  private owedReader: QdCliOwed | undefined;
  private pruneReader: QdCliWaiter | undefined;

  constructor(private readonly state: {
    config: QuarterdeckConfig;
    context: ExtensionContext;
    cursorStore: CursorStore;
    lease: PollerLease | undefined;
    lockFailed: boolean;
    lockTarget: { pythonExecutable: string; holderPath: string; lockPath: string };
    launchLinePath: string | undefined;
    inspectFolder: FolderInspector;
    pi: ExtensionApi;
    retry: RetryPolicy;
    reconcileIntervalMs: number;
    owedTimeoutMs: number;
    routineWindowMs: number;
    unackedReadTimeoutMs: number;
    pruneBeforeNotice: boolean;
    pendingIds: Map<string, MailClass>;
  }) {
    this.backoffMs = state.retry.initialMs;
    this.reconcileBackoffMs = state.retry.initialMs;
    this.refusalBackoffMs = state.retry.initialMs;
    this.pendingFresh = state.pendingIds;
    this.lease = state.lease;
    this.lockFailed = state.lockFailed;
    this.lockFailedPending = state.lockFailed;
    if (this.lease) this.attachLease(this.lease);
  }

  private attachLease(lease: PollerLease) {
    this.lease = lease;
    this.waiter = new QdCliWaiter(this.state.config);
    this.owedReader = new QdCliOwed(this.state.config, this.state.context, this.state.owedTimeoutMs);
    this.pruneReader = this.state.pruneBeforeNotice ? new QdCliWaiter(this.state.config) : undefined;
    lease.onLoss(() => this.stopPolling());
  }

  async start() {
    this.cursor = await this.state.cursorStore.read();
    this.lastWaitSuccessAt = Date.now();
    if (this.waiter) this.schedule(0);
  }

  deliver(messages: MailMessage[], advanceCursor = false) {
    if (this.canWakeMail()) {
      this.addToNotice(messages, advanceCursor);
      return this.queueDelivery(() => this.flushNotice());
    }
    if (!this.isPeer() || messages.length === 0) return Promise.resolve();
    return this.queueDelivery(async () => {
      if (this.stopped || this.pollerLost) return;
      const tookLease = !this.canWakeMail() && await this.tryTakeLease();
      if (!this.canWakeMail()) return;
      this.addToNotice(messages, advanceCursor);
      try {
        await this.flushNotice();
      } finally {
        if (tookLease && this.waiter && !this.stopped && !this.pollerLost) this.schedule(0);
      }
    });
  }

  private canWakeMail() {
    return !this.stopped && !this.pollerLost && (this.lease !== undefined || this.lockFailed);
  }

  private isPeer() {
    return !this.stopped && !this.pollerLost && this.lease === undefined && !this.lockFailed;
  }

  private async tryTakeLease() {
    const acquired = await PollerLease.acquire(this.state.lockTarget);
    if (acquired.kind === "held") return false;
    if (acquired.kind === "failed") {
      if (this.stopped || this.pollerLost) return false;
      this.lockFailed = true;
      this.lockFailedPending = true;
      this.reminderDue = true;
      return false;
    }
    if (this.stopped || this.pollerLost) {
      await acquired.lease.release().catch(() => undefined);
      return false;
    }
    let cursor: string | undefined;
    try {
      cursor = await this.state.cursorStore.read();
    } catch {
      await acquired.lease.release().catch(() => undefined);
      return false;
    }
    if (this.stopped || this.pollerLost) {
      await acquired.lease.release().catch(() => undefined);
      return false;
    }
    this.cursor = cursor;
    this.lastWaitSuccessAt = Date.now();
    this.attachLease(acquired.lease);
    return !this.stopped && !this.pollerLost;
  }

  private health(): WakeHealth {
    if (this.lockFailed) return "lock-failed";
    if (this.pollerLost) return "lease-lost";
    if (!this.lease) return "peer";
    if (Date.now() - this.lastWaitSuccessAt >= STALLED_AFTER_MS) return "stalled";
    return this.backoffMs > this.state.retry.initialMs ? "backoff" : "running";
  }

  async remindIfAbsent(newContext = false) {
    if (newContext) this.reminderSent = false;
    if (this.stopped || this.reminderSent) return;
    const health = this.health();
    if (health !== "lock-failed" && health !== "lease-lost") return;
    this.reminderDue = true;
    await this.queueDelivery(() => this.flushNotice()).catch(() => undefined);
  }

  async stop() {
    if (this.stopped) return;
    this.stopped = true;
    try {
      if (this.timer !== undefined) this.state.context.clearTimer(this.timer);
    } catch {
    }
    this.timer = undefined;
    try {
      if (this.noticeTimer !== undefined) this.state.context.clearTimer(this.noticeTimer);
    } catch {
    }
    this.noticeTimer = undefined;
    this.closeWindow();
    try {
      await this.waiter?.stop();
    } catch {
    }
    try {
      await this.pruneReader?.stop();
    } catch {
    }
    try {
      await this.owedReader?.stop();
    } catch {
    }
    try {
      await this.lease?.release();
    } catch {
    }
    await this.deliveryTail.catch(() => undefined);
  }

  private schedule(delay: number) {
    if (this.stopped || this.pollerLost || !this.waiter) return;
    this.timer = this.state.context.setTimeout(() => {
      this.timer = undefined;
      void this.pollOnce().catch(() => undefined);
    }, delay);
  }

  private async pollOnce() {
    if (this.stopped || this.pollerLost || !this.waiter) return;
    if (this.pendingFresh.size + this.pendingReminders.size >= MAX_PENDING_IDS) {
      this.pollPaused = true;
      return;
    }
    try {
      if (Date.now() >= this.nextReconcileAt) await this.reconcile();
      if (this.stopped || this.pollerLost) return;
      const page = await this.waiter.wait(this.pendingCursor ?? this.cursor).catch((error: unknown) => {
        this.noteFailure(error);
        throw error;
      });
      if (this.stopped || this.pollerLost) return;
      this.noteSuccess();
      await this.deliver(page.messages, true);
      this.backoffMs = this.state.retry.initialMs;
      this.schedule(this.state.retry.successMs ?? 250);
    } catch {
      if (this.stopped || this.pollerLost) return;
      const delay = this.backoffMs;
      this.backoffMs = Math.min(this.state.retry.maximumMs, Math.max(delay + 1, delay * 2));
      this.schedule(delay);
    }
  }

  private stopPolling() {
    this.pollerLost = true;
    try {
      if (this.timer !== undefined) this.state.context.clearTimer(this.timer);
    } catch {
    }
    this.timer = undefined;
    this.closeWindow();
    this.pendingFresh.clear();
    this.pendingReminders.clear();
    this.pendingOwed.clear();
    this.pendingCursor = undefined;
    void this.waiter?.stop().catch(() => undefined);
    void this.pruneReader?.stop().catch(() => undefined);
    void this.owedReader?.stop().catch(() => undefined);
    void this.remindIfAbsent().catch(() => undefined);
  }

  private noteSuccess() {
    this.lastWaitSuccessAt = Date.now();
    this.lastStalledAt = Number.NEGATIVE_INFINITY;
    this.stalledPending = false;
  }

  private noteFailure(error: unknown) {
    if (this.stopped || this.pollerLost) return;
    const now = Date.now();
    if (error instanceof UnreadableMail) {
      if (now - this.lastUnreadableAt < UNREADABLE_NOTICE_INTERVAL_MS) return;
      this.unreadablePending = true;
    } else {
      if (now - this.lastWaitSuccessAt < STALLED_AFTER_MS || now - this.lastStalledAt < STALLED_NOTICE_INTERVAL_MS) return;
      this.stalledPending = true;
    }
    void this.queueDelivery(() => this.flushNotice()).catch(() => undefined);
  }

  private async reconcile() {
    if (!this.waiter) return;
    let page: WaitPage;
    try {
      page = await this.waiter.wait(undefined, 0);
    } catch {
      if (this.stopped || this.pollerLost) return;
      const delay = this.reconcileBackoffMs;
      this.reconcileBackoffMs = Math.min(this.state.reconcileIntervalMs, delay * 2);
      this.nextReconcileAt = Date.now() + delay;
      return;
    }
    if (this.stopped || this.pollerLost) return;
    this.noteSuccess();
    this.reconcileBackoffMs = this.state.retry.initialMs;
    this.nextReconcileAt = Date.now() + this.state.reconcileIntervalMs;
    await this.queueDelivery(async () => {
      if (!this.canWakeMail()) return;
      this.addToNotice(page.messages, false);
      this.remindNow(page.messages);
      await this.flushNotice();
    }).catch(() => undefined);
    void this.remindOwed().catch(() => undefined);
  }

  private queueDelivery(operation: () => void | Promise<void>) {
    const delivery = this.deliveryTail.then(operation);
    this.deliveryTail = delivery.catch(() => undefined);
    return delivery;
  }

  private resumePolling() {
    if (!this.pollPaused || this.pendingFresh.size + this.pendingReminders.size >= MAX_PENDING_IDS) return;
    this.pollPaused = false;
    this.schedule(0);
  }

  private addToNotice(messages: MailMessage[], advanceCursor: boolean) {
    if (!this.canWakeMail()) return;
    for (const message of messages) {
      if (!this.wakeRecords.has(message.id) && !retainFreshMail(this.pendingFresh, message, this.pendingReminders.size)) break;
      if (advanceCursor) this.pendingCursor = message.id;
    }
    this.ensureWindow();
  }

  private remindNow(messages: MailMessage[]) {
    if (this.stopped) return;
    const now = Date.now();
    for (const message of messages) {
      const record = this.wakeRecords.get(message.id);
      if (!record || now - record.wokenAt < this.state.reconcileIntervalMs) continue;
      if (record.remindedAt !== undefined && now - record.remindedAt < this.state.reconcileIntervalMs) continue;
      if (!retainPendingId(this.pendingReminders, message.id, this.pendingFresh.size)) break;
    }
  }

  async nudge() {
    if (!this.owedReader || this.stopped || this.pollerLost) return;
    const entries = await this.readOwed();
    if (!entries || this.stopped || this.pollerLost) return;
    await this.queueDelivery(async () => {
      if (this.stopped) return;
      this.pruneOwed(entries);
      const now = Date.now();
      const due = entries.filter((entry) => this.owedDue(entry.id, now)).map((entry) => entry.id);
      if (due.length === 0) return;
      const admitted = await sendWake(this.state.pi, {
        customType: CUSTOM_MESSAGE_TYPE,
        content: owedNotice(due.length),
        display: true,
      });
      if (admitted) this.stampOwed(due, now);
    }).catch(() => undefined);
  }

  private async remindOwed() {
    const entries = await this.readOwed();
    if (!entries || this.stopped || this.pollerLost) return;
    await this.queueDelivery(async () => {
      if (this.stopped) return;
      this.pruneOwed(entries);
      const now = Date.now();
      for (const entry of entries) {
        if (this.owedDue(entry.id, now)) this.pendingOwed.add(entry.id);
      }
      await this.flushNotice();
    }).catch(() => undefined);
  }

  private async readOwed(): Promise<OwedEntry[] | undefined> {
    const reader = this.owedReader;
    if (!reader) return undefined;
    const earlier = this.owedTail;
    const turn = Promise.withResolvers<void>();
    this.owedTail = turn.promise;
    try {
      await earlier;
      if (this.stopped || this.pollerLost) return undefined;
      return await reader.read();
    } catch {
      return undefined;
    } finally {
      turn.resolve();
    }
  }

  private pruneOwed(entries: OwedEntry[]) {
    const owed = new Set(entries.map((entry) => entry.id));
    for (const id of this.pendingOwed) {
      if (!owed.has(id)) this.pendingOwed.delete(id);
    }
    for (const id of this.owedNoticedAt.keys()) {
      if (!owed.has(id)) this.owedNoticedAt.delete(id);
    }
  }

  private owedDue(id: string, now: number) {
    const noticed = this.owedNoticedAt.get(id);
    return noticed === undefined || now - noticed >= this.state.reconcileIntervalMs;
  }

  private stampOwed(ids: string[], now: number) {
    for (const id of ids) {
      this.owedNoticedAt.set(id, now);
      this.pendingOwed.delete(id);
    }
  }

  private scheduleNotice(delay: number) {
    if (this.stopped || this.noticeTimer !== undefined) return;
    this.noticeTimer = this.state.context.setTimeout(() => {
      this.noticeTimer = undefined;
      return this.queueDelivery(() => this.flushNotice()).catch(() => this.scheduleNotice(this.backoffMs));
    }, delay);
  }

  private async flushNotice() {
    if (this.stopped) return;
    await this.flushFresh();
    if (this.stopped) return;
    const count = this.pendingReminders.size;
    const owedCount = this.pendingOwed.size;
    const special = this.lockFailedPending
      ? LOCK_FAILED_NOTICE
      : this.unreadablePending ? UNREADABLE_NOTICE : this.stalledPending ? STALLED_NOTICE : undefined;
    if (count > 0 || special !== undefined || owedCount > 0) {
      const remaining = this.lastNoticeAt + NOTICE_INTERVAL_MS - Date.now();
      if (remaining > 0) {
        this.scheduleNotice(remaining);
        return;
      }
      if (this.noticeTimer !== undefined) this.state.context.clearTimer(this.noticeTimer);
      this.noticeTimer = undefined;
      this.lastNoticeAt = Date.now();
      const reminders = [...this.pendingReminders];
      const owed = count === 0 && special === undefined ? [...this.pendingOwed] : [];
      const admitted = await sendWake(this.state.pi, {
        customType: CUSTOM_MESSAGE_TYPE,
        content: special ?? (owed.length > 0
          ? owedNotice(owed.length)
          : `Quarterdeck: ${count} mail still unhandled after 10 minutes. ${READ_AND_ACK}`),
        display: true,
      });
      if (!admitted) {
        this.scheduleNotice(Math.max(this.backoffMs, this.lastNoticeAt + NOTICE_INTERVAL_MS - Date.now()));
        throw new Error("Quarterdeck notice was refused before admission");
      }
      const now = Date.now();
      if (special === LOCK_FAILED_NOTICE) {
        this.lockFailedPending = false;
      } else if (special === UNREADABLE_NOTICE) {
        this.lastUnreadableAt = now;
        this.unreadablePending = false;
      } else if (special === STALLED_NOTICE) {
        this.lastStalledAt = now;
        this.stalledPending = false;
      } else if (owed.length > 0) {
        this.stampOwed(owed, now);
      } else {
        for (const id of reminders) {
          const record = this.wakeRecords.get(id);
          if (record) record.remindedAt = now;
          this.pendingReminders.delete(id);
        }
        this.resumePolling();
      }
    } else if (this.reminderDue && this.lastNoticeAt + NOTICE_INTERVAL_MS <= Date.now()) {
      await this.sendReminder();
    }
    if (this.pendingReminders.size > 0 || this.lockFailedPending || this.unreadablePending || this.stalledPending) {
      this.scheduleNotice(Math.max(0, this.lastNoticeAt + NOTICE_INTERVAL_MS - Date.now()));
      return;
    }
    if (this.pendingOwed.size > 0) this.scheduleNotice(Math.max(0, this.lastNoticeAt + NOTICE_INTERVAL_MS - Date.now()));
    if (this.reminderDue) this.scheduleNotice(Math.max(0, this.lastNoticeAt + NOTICE_INTERVAL_MS - Date.now()));
    if (this.pendingFresh.size > 0) return;
    if (this.pendingCursor !== undefined && !this.pollerLost) {
      const written = this.pendingCursor;
      await this.state.cursorStore.write(written);
      this.cursor = written;
      if (this.pendingCursor === written) this.pendingCursor = undefined;
    }
  }

  private async flushFresh() {
    if (!this.canWakeMail()) {
      this.closeWindow();
      this.pendingFresh.clear();
      return;
    }
    if (this.pendingFresh.size === 0) {
      this.closeWindow();
      return;
    }
    const retryIn = this.nextFreshRetryAt - Date.now();
    if (retryIn > 0) {
      this.scheduleFreshRetry(retryIn);
      return;
    }
    if (!this.freshDue()) {
      this.ensureWindow();
      return;
    }
    await this.pruneAcked();
    if (!this.canWakeMail()) {
      this.closeWindow();
      this.pendingFresh.clear();
      return;
    }
    if (this.pendingFresh.size === 0) {
      this.closeWindow();
      return;
    }
    const ids = [...this.pendingFresh.keys()];
    let urgent = 0;
    for (const id of ids) {
      if (this.pendingFresh.get(id) === "urgent") urgent += 1;
    }
    this.closeWindow();
    const admitted = await sendWake(this.state.pi, {
      customType: CUSTOM_MESSAGE_TYPE,
      content: freshNotice(urgent, ids.length - urgent),
      display: true,
    });
    if (!admitted) {
      this.windowElapsed = true;
      const delay = this.refusalDelay();
      this.nextFreshRetryAt = Date.now() + delay;
      this.scheduleFreshRetry(delay);
      throw new Error("Quarterdeck notice was refused before admission");
    }
    const now = Date.now();
    this.nextFreshRetryAt = Number.NEGATIVE_INFINITY;
    this.refusalBackoffMs = this.state.retry.initialMs;
    for (const id of ids) {
      this.remember(id, now);
      this.pendingFresh.delete(id);
    }
    this.resumePolling();
  }

  private freshDue() {
    if (this.pendingFresh.size === 0) return false;
    if (this.windowElapsed || this.state.routineWindowMs === 0) return true;
    for (const urgency of this.pendingFresh.values()) {
      if (urgency === "urgent") return true;
    }
    return false;
  }

  private ensureWindow() {
    if (this.stopped || this.windowTimer !== undefined || this.pendingFresh.size === 0 || this.freshDue()) return;
    this.windowTimer = this.state.context.setTimeout(() => {
      this.windowTimer = undefined;
      this.windowElapsed = true;
      return this.queueDelivery(() => this.flushNotice()).catch(() => this.scheduleNotice(this.backoffMs));
    }, this.state.routineWindowMs);
  }

  private closeWindow() {
    this.windowElapsed = false;
    this.clearFreshRetry();
    if (this.windowTimer === undefined) return;
    const timer = this.windowTimer;
    this.windowTimer = undefined;
    try {
      this.state.context.clearTimer(timer);
    } catch {
    }
  }

  private scheduleFreshRetry(delay: number) {
    if (this.stopped || this.freshRetryTimer !== undefined) return;
    this.freshRetryTimer = this.state.context.setTimeout(() => {
      this.freshRetryTimer = undefined;
      return this.queueDelivery(() => this.flushNotice()).catch(() => this.scheduleNotice(this.backoffMs));
    }, delay);
  }

  private clearFreshRetry() {
    if (this.freshRetryTimer === undefined) return;
    const timer = this.freshRetryTimer;
    this.freshRetryTimer = undefined;
    try {
      this.state.context.clearTimer(timer);
    } catch {
    }
  }

  private refusalDelay() {
    const delay = this.refusalBackoffMs;
    this.refusalBackoffMs = Math.min(this.state.retry.maximumMs, Math.max(delay + 1, delay * 2));
    return delay;
  }

  private async pruneAcked() {
    const reader = this.pruneReader;
    if (!reader || this.pollerLost) return;
    const candidates = [...this.pendingFresh.keys()];
    const page = await this.readUnacked(reader);
    if (!page || page.more || this.stopped) return;
    const unacked = new Set(page.messages.map((message) => message.id));
    for (const id of candidates) {
      if (!unacked.has(id)) this.pendingFresh.delete(id);
    }
    this.resumePolling();
  }

  private async readUnacked(reader: QdCliWaiter) {
    let timedOut = false;
    let timer: unknown;
    try {
      timer = this.state.context.setTimeout(() => {
        timedOut = true;
        void reader.stop().catch(() => undefined);
      }, this.state.unackedReadTimeoutMs);
      const page = await reader.wait(undefined, 0);
      return timedOut ? undefined : page;
    } catch {
      return undefined;
    } finally {
      try {
        if (timer !== undefined) this.state.context.clearTimer(timer);
      } catch {
      }
    }
  }

  private async sendReminder() {
    this.reminderDue = false;
    const message = await reminderMessage(this.state.launchLinePath, this.state.config.homeFolder, this.state.inspectFolder);
    if (this.stopped) return;
    const previousNoticeAt = this.lastNoticeAt;
    this.lastNoticeAt = Date.now();
    if (await sendWake(this.state.pi, message)) {
      this.reminderSent = true;
      this.reminderDue = false;
    } else {
      this.lastNoticeAt = previousNoticeAt;
    }
  }

  private remember(id: string, wokenAt: number) {
    if (this.wakeRecords.has(id)) return;
    this.seenOrder.push(id);
    this.wakeRecords.set(id, { wokenAt });
    if (this.seenOrder.length <= SEEN_MESSAGE_IDS) return;
    const oldest = this.seenOrder.shift();
    if (oldest !== undefined) this.wakeRecords.delete(oldest);
  }

}

class QdCliWaiter {
  private stopCurrent: (() => Promise<void>) | undefined;

  constructor(private readonly config: QuarterdeckConfig) {}

  async wait(cursor: string | undefined, timeoutSeconds = this.config.waitTimeoutSeconds) {
    if (this.stopCurrent) throw new Error("Quarterdeck wait overlap");
    const command = [
      this.config.qdExecutable,
      "--config",
      this.config.botConfigPath,
      "wait",
    ];
    if (cursor !== undefined) command.push("--after", cursor);
    command.push("--timeout", String(timeoutSeconds));

    const child = Bun.spawn(command, {
      env: safeChildEnvironment(),
      stdin: "ignore",
      stdout: "pipe",
      stderr: "ignore",
    });
    const stop = async () => {
      try {
        child.kill("SIGTERM");
      } catch {
      }
      await child.exited.catch(() => undefined);
    };
    this.stopCurrent = stop;
    try {
      const exited = child.exited.catch(() => -1);
      const page = await readPage(child.stdout);
      if (page.more) {
        await stop();
        return page;
      }
      if ((await exited) !== 0) throw new Error("Quarterdeck wait failed");
      return page;
    } catch (error) {
      await stop();
      throw error;
    } finally {
      if (this.stopCurrent === stop) this.stopCurrent = undefined;
    }
  }

  async stop() {
    await this.stopCurrent?.();
  }
}

class QdCliOwed {
  private stopCurrent: (() => Promise<void>) | undefined;
  private stopped = false;

  constructor(
    private readonly config: QuarterdeckConfig,
    private readonly context: ExtensionContext,
    private readonly timeoutMs: number,
  ) {}

  async read(): Promise<OwedEntry[]> {
    if (this.stopped || this.stopCurrent) throw new Error("Quarterdeck owed read is unavailable");
    const child = Bun.spawn([this.config.qdExecutable, "--config", this.config.botConfigPath, "owed"], {
      env: safeChildEnvironment(),
      stdin: "ignore",
      stdout: "pipe",
      stderr: "ignore",
    });
    const exited = child.exited.catch(() => -1);
    const stop = async () => {
      try {
        child.kill("SIGTERM");
      } catch {
      }
      await exited;
    };
    this.stopCurrent = stop;
    let timedOut = false;
    let timer: unknown;
    try {
      timer = this.context.setTimeout(() => {
        timedOut = true;
        void stop().catch(() => undefined);
      }, this.timeoutMs);
      const entries = await readOwedEntries(child.stdout);
      const code = await exited;
      if (timedOut || code !== 0) throw new Error("Quarterdeck owed failed");
      return entries;
    } catch (error) {
      await stop();
      throw error;
    } finally {
      try {
        if (timer !== undefined) this.context.clearTimer(timer);
      } catch {
      }
      if (this.stopCurrent === stop) this.stopCurrent = undefined;
    }
  }

  async stop() {
    this.stopped = true;
    await this.stopCurrent?.();
  }
}

class CursorStore {
  constructor(private readonly path: string) {}

  async read() {
    try {
      const info = await lstat(this.path);
      assertPrivateRegularFile(info, "cursor");
      const value = (await readFile(this.path, "utf8")).trim();
      if (!validCursor(value)) throw new Error("Quarterdeck cursor is invalid");
      return value;
    } catch (error) {
      if (isErrno(error, "ENOENT")) return undefined;
      throw error;
    }
  }

  async write(cursor: string) {
    if (!validCursor(cursor)) throw new Error("Quarterdeck cursor is invalid");
    const temporary = `${this.path}.tmp-${process.pid}-${randomUUID()}`;
    let handle;
    try {
      handle = await open(temporary, "wx", 0o600);
      await handle.writeFile(`${cursor}\n`, "utf8");
      await handle.sync();
      await handle.close();
      handle = undefined;
      await rename(temporary, this.path);
      await chmod(this.path, 0o600);
    } finally {
      await handle?.close().catch(() => undefined);
      await unlink(temporary).catch((error) => {
        if (!isErrno(error, "ENOENT")) throw error;
      });
    }
  }
}

type LeaseResult = { kind: "lease"; lease: PollerLease } | { kind: "held" } | { kind: "failed" };

function holderEnded(exitCode: number): LeaseResult {
  return exitCode === HOLDER_BUSY_EXIT ? { kind: "held" } : { kind: "failed" };
}

class PollerLease {
  private readonly lossHandlers = new Set<() => void>();
  private lost = false;
  private released = false;

  private constructor(
    private readonly stopHolder: () => void,
    private readonly holderExited: Promise<number>,
  ) {
    void holderExited.then(
      () => this.markLost(),
      () => this.markLost(),
    ).catch(() => undefined);
  }

  static async acquire(input: { pythonExecutable: string; holderPath: string; lockPath: string }): Promise<LeaseResult> {
    try {
      const lock = await open(
        input.lockPath,
        constants.O_WRONLY | constants.O_CREAT | constants.O_NOFOLLOW,
        0o600,
      );
      try {
        const info = await lock.stat();
        assertPrivateRegularFile(info, "poller lock");
        await lock.chmod(0o600);
      } finally {
        await lock.close().catch(() => undefined);
      }

      const holder = Bun.spawn([input.pythonExecutable, "-I", "-B", input.holderPath, input.lockPath], {
        env: safeChildEnvironment(),
        stdin: "pipe",
        stdout: "pipe",
        stderr: "ignore",
      });
      try {
        return await PollerLease.awaitLock(holder);
      } catch {
        holder.kill("SIGTERM");
        return { kind: "failed" };
      }
    } catch {
      return { kind: "failed" };
    }
  }

  private static async awaitLock(holder: Subprocess<"pipe", "pipe", "ignore">): Promise<LeaseResult> {
    const reader = holder.stdout.getReader();
    const first = await Promise.race([
      reader.read().then(
        (result) => ({ kind: "read" as const, result }),
        () => ({ kind: "unreadable" as const }),
      ),
      holder.exited.then((exitCode) => ({ kind: "exit" as const, exitCode })),
    ]);
    reader.releaseLock();
    if (first.kind === "exit") return holderEnded(first.exitCode);
    if (first.kind === "unreadable") {
      holder.kill("SIGTERM");
      return { kind: "failed" };
    }
    if (first.result.done) return holderEnded(await holder.exited);
    if (new TextDecoder().decode(first.result.value) !== "locked\n") {
      holder.kill("SIGTERM");
      return { kind: "failed" };
    }
    return { kind: "lease", lease: new PollerLease(() => holder.kill("SIGTERM"), holder.exited) };
  }

  onLoss(handler: () => void) {
    if (this.lost) {
      handler();
      return;
    }
    this.lossHandlers.add(handler);
  }

  async release() {
    if (this.released) return;
    this.released = true;
    this.lossHandlers.clear();
    this.stopHolder();
    await this.holderExited.catch(() => undefined);
  }

  private markLost() {
    if (this.released || this.lost) return;
    this.lost = true;
    for (const handler of this.lossHandlers) {
      try {
        handler();
      } catch {
      }
    }
    this.lossHandlers.clear();
  }
}

class UnreadableMail extends Error {}

async function readPage(stream: ReadableStream<Uint8Array>): Promise<WaitPage> {
  const reader = stream.getReader();
  const decoder = new TextDecoder();
  const messages: MailMessage[] = [];
  let buffered = "";
  let pageBytes = 0;
  let more = false;
  const admit = (line: string) => {
    if (line.length === 0) return true;
    const bytes = Buffer.byteLength(line);
    if (bytes > MAX_LINE_BYTES) throw new UnreadableMail("Quarterdeck wait line is too large");
    if (messages.length >= PAGE_MESSAGES || (messages.length > 0 && pageBytes + bytes + 1 > PAGE_BYTES)) return false;
    messages.push(parseMessageJson(line));
    pageBytes += bytes + 1;
    return true;
  };
  try {
    while (!more) {
      const { done, value } = await reader.read();
      if (done) break;
      buffered += decoder.decode(value, { stream: true });
      let newline = buffered.indexOf("\n");
      while (newline >= 0 && !more) {
        more = !admit(buffered.slice(0, newline));
        if (!more) {
          buffered = buffered.slice(newline + 1);
          newline = buffered.indexOf("\n");
        }
      }
      if (!more && Buffer.byteLength(buffered) > MAX_LINE_BYTES) throw new UnreadableMail("Quarterdeck wait line is too large");
    }
    if (!more) {
      buffered += decoder.decode();
      more = !admit(buffered);
    }
    if (more) await reader.cancel().catch(() => undefined);
    return { messages, more };
  } catch (error) {
    await reader.cancel().catch(() => undefined);
    throw error;
  } finally {
    reader.releaseLock();
  }
}

function parseMessageJson(line: string) {
  let value: unknown;
  try {
    value = JSON.parse(line);
  } catch {
    throw new UnreadableMail("Quarterdeck wait returned invalid JSON");
  }
  return parseMessage(value);
}

function parseMessage(value: unknown): MailMessage {
  if (typeof value !== "object" || value === null || Array.isArray(value)) {
    throw new UnreadableMail("Quarterdeck mail is invalid");
  }
  if (!("id" in value) || !("sender" in value) || !("subject" in value)) {
    throw new UnreadableMail("Quarterdeck mail is invalid");
  }
  if (typeof value.id !== "string" || typeof value.sender !== "string" || typeof value.subject !== "string") {
    throw new UnreadableMail("Quarterdeck mail is invalid");
  }
  if (!validCursor(value.id)) throw new UnreadableMail("Quarterdeck message id is invalid");
  return { id: value.id, sender: value.sender, subject: value.subject };
}

function parseNotification(value: unknown): McpNotification | undefined {
  if (typeof value !== "object" || value === null || Array.isArray(value)) return undefined;
  if (!("server" in value) || !("method" in value) || !("params" in value)) return undefined;
  if (typeof value.server !== "string" || typeof value.method !== "string") return undefined;
  return { server: value.server, method: value.method, params: value.params };
}

function parseNotificationMessages(params: unknown) {
  if (typeof params !== "object" || params === null || Array.isArray(params) || !("messages" in params)) return [];
  if (!Array.isArray(params.messages) || params.messages.length > MAX_BATCH_MESSAGES) return [];
  try {
    return params.messages.map(parseMessage);
  } catch {
    return [];
  }
}

async function readOwedEntries(stream: ReadableStream<Uint8Array>): Promise<OwedEntry[]> {
  const reader = stream.getReader();
  const decoder = new TextDecoder();
  const entries = new Map<string, OwedEntry>();
  let buffered = "";
  let lines = 0;
  let total = 0;
  const admit = (line: string) => {
    if (line.length === 0) return;
    lines += 1;
    if (lines > MAX_OWED_ENTRIES || Buffer.byteLength(line) > MAX_OWED_LINE_BYTES) {
      throw new Error("Quarterdeck owed output is too large");
    }
    const entry = parseOwedLine(line);
    if (!entries.has(entry.id)) entries.set(entry.id, entry);
  };
  try {
    for (;;) {
      const { done, value } = await reader.read();
      if (done) break;
      total += value.byteLength;
      if (total > MAX_OWED_BYTES) throw new Error("Quarterdeck owed output is too large");
      buffered += decoder.decode(value, { stream: true });
      let newline = buffered.indexOf("\n");
      while (newline >= 0) {
        admit(buffered.slice(0, newline));
        buffered = buffered.slice(newline + 1);
        newline = buffered.indexOf("\n");
      }
      if (Buffer.byteLength(buffered) > MAX_OWED_LINE_BYTES) throw new Error("Quarterdeck owed output is too large");
    }
    buffered += decoder.decode();
    admit(buffered);
    return [...entries.values()];
  } catch (error) {
    await reader.cancel().catch(() => undefined);
    throw error;
  } finally {
    reader.releaseLock();
  }
}

function parseOwedLine(line: string): OwedEntry {
  let value: unknown;
  try {
    value = JSON.parse(line);
  } catch {
    throw new Error("Quarterdeck owed line is invalid");
  }
  if (typeof value !== "object" || value === null || Array.isArray(value)) throw new Error("Quarterdeck owed line is invalid");
  if (Object.keys(value).length !== 2 || !("id" in value) || !("sent" in value)) throw new Error("Quarterdeck owed line is invalid");
  const { id, sent } = value;
  if (typeof id !== "string" || !validCursor(id) || typeof sent !== "string" || !OWED_SENT.test(sent)) {
    throw new Error("Quarterdeck owed line is invalid");
  }
  return { id, sent };
}

function owedNotice(count: number) {
  const subject = count === 1 ? "chat from the Captain is" : "chats from the Captain are";
  return `Quarterdeck: ${count} ${subject} still waiting for your reply. ${REPLY_HINT}`;
}

function freshNotice(urgent: number, routine: number) {
  return `Quarterdeck: ${urgent + routine} new mail (${urgent} urgent, ${routine} routine). ${READ_AND_ACK}`;
}

function classify(message: MailMessage): MailClass {
  if (message.sender.split("@", 1)[0].toLowerCase() === CAPTAIN_SENDER) return "urgent";
  const word = URGENT_SUBJECT_WORD.exec(message.subject);
  return word !== null && !LETTER.test(message.subject.slice(word[0].length)) ? "urgent" : "routine";
}

function isCompletedRun(event: unknown) {
  return typeof event === "object" && event !== null
    && "state" in event && event.state === "settled"
    && "outcome" in event && event.outcome === "completed";
}


function retainPendingId(pending: Set<string>, id: string, otherPending = 0) {
  if (pending.has(id)) return true;
  if (pending.size + otherPending >= MAX_PENDING_IDS) return false;
  pending.add(id);
  return true;
}

function retainFreshMail(pending: Map<string, MailClass>, message: MailMessage, otherPending = 0) {
  const urgency = classify(message);
  if (pending.has(message.id)) {
    if (urgency === "urgent") pending.set(message.id, urgency);
    return true;
  }
  if (pending.size + otherPending >= MAX_PENDING_IDS) return false;
  pending.set(message.id, urgency);
  return true;
}

export function configFromEnvironment(): QuarterdeckConfig {
  const homeFolder = homedir();
  return {
    botConfigPath: requiredEnvironment("QUARTERDECK_CONFIG"),
    cursorRoot: process.env.QUARTERDECK_CURSOR_ROOT ?? join(homeFolder, ".config", "quarterdeck"),
    homeFolder,
    mcpServer: process.env.QUARTERDECK_MCP_SERVER ?? "quarterdeck",
    qdExecutable: process.env.QUARTERDECK_QD ?? "qd.py",
    launchLinePath: process.env.QUARTERDECK_LAUNCH_LINE || undefined,
    waitTimeoutSeconds: 300,
  };
}

async function readConfiguredBot(path: string) {
  let document: unknown;
  try {
    document = JSON.parse(await readFile(path, "utf8"));
  } catch {
    throw new Error("Quarterdeck client configuration is invalid");
  }
  if (typeof document !== "object" || document === null || Array.isArray(document) || !("adapter" in document)) {
    throw new Error("Quarterdeck client configuration has no bot identity");
  }
  const adapter = document.adapter;
  if (typeof adapter !== "object" || adapter === null || Array.isArray(adapter) || !("bot" in adapter)) {
    throw new Error("Quarterdeck client configuration has no bot identity");
  }
  const bot = adapter.bot;
  if (typeof bot !== "string" || !/^[a-z][a-z0-9-]{0,62}$/.test(bot)) {
    throw new Error("Quarterdeck client configuration has an invalid bot identity");
  }
  return bot;
}

function requiredEnvironment(name: string) {
  const value = process.env[name];
  if (!value) throw new Error(`${name} is required`);
  return value;
}

function normalizeRetry(retry: RetryPolicy): RetryPolicy {
  if (!Number.isSafeInteger(retry.initialMs) || retry.initialMs < 1) throw new Error("retry initialMs is invalid");
  if (!Number.isSafeInteger(retry.maximumMs) || retry.maximumMs < retry.initialMs) {
    throw new Error("retry maximumMs is invalid");
  }
  if (retry.successMs !== undefined && (!Number.isSafeInteger(retry.successMs) || retry.successMs < 0)) {
    throw new Error("retry successMs is invalid");
  }
  return { ...retry };
}

function normalizeReconcileInterval(value: number) {
  if (!Number.isSafeInteger(value) || value < 1) throw new Error("reconcile interval is invalid");
  return value;
}

function normalizeOwedTimeout(value: number) {
  if (!Number.isSafeInteger(value) || value < 1) throw new Error("owed timeout is invalid");
  return value;
}

function normalizeRoutineWindow(value: number) {
  if (!Number.isSafeInteger(value) || value < 0) throw new Error("routine window is invalid");
  return value;
}

function normalizeUnackedReadTimeout(value: number) {
  if (!Number.isSafeInteger(value) || value < 1) throw new Error("unacked read timeout is invalid");
  return value;
}

async function ensurePrivateDirectory(path: string) {
  await mkdir(path, { recursive: true, mode: 0o700 });
  const info = await lstat(path);
  if (!info.isDirectory() || info.isSymbolicLink()) throw new Error("Quarterdeck bot directory is invalid");
  if (typeof process.getuid === "function" && info.uid !== process.getuid()) {
    throw new Error("Quarterdeck bot directory has the wrong owner");
  }
  await chmod(path, 0o700);
}

function assertPrivateRegularFile(info: { isFile(): boolean; mode: number; nlink: number; uid: number }, label: string) {
  if (!info.isFile() || info.nlink !== 1) throw new Error(`Quarterdeck ${label} is invalid`);
  if (typeof process.getuid === "function" && info.uid !== process.getuid()) {
    throw new Error(`Quarterdeck ${label} has the wrong owner`);
  }
  if ((info.mode & 0o777) !== 0o600) throw new Error(`Quarterdeck ${label} must be mode 0600`);
}

function validCursor(value: string) {
  return value.length > 0 && value.length <= 4_096 && !/[\r\n\u0000]/.test(value);
}

function safeChildEnvironment() {
  const environment: Record<string, string> = {
    HOME: process.env.HOME ?? homedir(),
    LANG: "C.UTF-8",
    LC_ALL: "C.UTF-8",
    PATH: process.env.PATH ?? "/usr/local/bin:/usr/bin:/bin",
  };
  if (process.env.XDG_CONFIG_HOME) environment.XDG_CONFIG_HOME = process.env.XDG_CONFIG_HOME;
  return environment;
}

function isErrno(error: unknown, code: string): error is NodeJS.ErrnoException {
  return typeof error === "object" && error !== null && "code" in error && error.code === code;
}

async function sendWake(pi: ExtensionApi, message: WakeMessage) {
  try {
    if (typeof pi.sendMessageWithReceipt === "function") {
      const receipt = await pi.sendMessageWithReceipt(message, { deliverAs: "aside", triggerTurn: true });
      return receipt.admitted;
    }
    pi.sendMessage(message, { deliverAs: "aside", triggerTurn: true });
  } catch {
    return true;
  }
  return true;
}

async function reminderMessage(launchLinePath: string | undefined, homeFolder: string, inspectFolder: FolderInspector): Promise<WakeMessage> {
  const line = launchLinePath === undefined ? undefined : await readLaunchLine(launchLinePath, homeFolder, inspectFolder);
  return {
    customType: WAKE_HEALTH_MESSAGE_TYPE,
    content: line === undefined ? WAKE_ABSENT_NO_LINE_REMINDER : `${WAKE_ABSENT_REMINDER}\`${line}\``,
    display: true,
  };
}

async function parentFoldersAreClosed(file: string, homeFolder: string, inspectFolder: FolderInspector) {
  const home = resolve(homeFolder);
  let folder = dirname(file);
  const fromHome = relative(home, folder);
  if (isAbsolute(fromHome) || fromHome === ".." || fromHome.startsWith(`..${sep}`)) return false;
  let aboveHome = false;
  while (true) {
    const info = await inspectFolder(folder);
    if (!info.isDirectory() || (info.mode & 0o022) !== 0) return false;
    if (typeof process.getuid === "function" && info.uid !== process.getuid() && info.uid !== 0) return false;
    if (aboveHome && info.uid === 0 && (info.mode & STICKY_BIT) !== 0) return false;
    const parent = dirname(folder);
    if (parent === folder) return true;
    aboveHome = aboveHome || folder === home;
    folder = parent;
  }
}

async function readLaunchLine(path: string, homeFolder: string, inspectFolder: FolderInspector) {
  let handle;
  try {
    const file = resolve(path);
    if (!(await parentFoldersAreClosed(file, homeFolder, inspectFolder))) return undefined;
    handle = await open(file, constants.O_RDONLY | constants.O_NOFOLLOW | constants.O_NONBLOCK);
    const info = await handle.stat();
    if (!info.isFile() || info.nlink !== 1 || info.size > MAX_LAUNCH_LINE_BYTES) return undefined;
    if (typeof process.getuid === "function" && info.uid !== process.getuid()) return undefined;
    const mode = info.mode & 0o777;
    if (mode !== 0o600 && mode !== 0o400) return undefined;
    const buffer = Buffer.alloc(MAX_LAUNCH_LINE_BYTES + 1);
    const { bytesRead } = await handle.read(buffer, 0, buffer.length, 0);
    const line = buffer.toString("utf8", 0, bytesRead).replace(/\n$/, "");
    return bytesRead <= MAX_LAUNCH_LINE_BYTES && /^[ -~]+$/.test(line) && !line.includes("`") && line.trim() !== "" ? line : undefined;
  } catch {
    return undefined;
  } finally {
    await handle?.close().catch(() => undefined);
  }
}

export default createQuarterdeckExtension();
