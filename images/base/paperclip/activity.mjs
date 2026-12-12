// Runs beside the pinned server in /opt/paperclip. Use Paperclip's own timer
// policy (daily caps, actionable work and paused agents) and monitor deferrals.
// The gateway receives only aggregate times and activity, never task content.
import postgres from "postgres";
import { drizzle } from "drizzle-orm/postgres-js";
import { sql } from "drizzle-orm";
import { readIdleAgentTimerSchedule } from "./node_modules/@paperclipai/server/dist/services/heartbeat/idle-timer-schedule.js";
import {
  nextIssueMonitorAtSelectSql, nextIssueMonitorWhereCondition,
} from "./node_modules/@paperclipai/server/dist/services/heartbeat/issue-monitor-deferral.js";

const client = postgres({
  host: "127.0.0.1", port: 54329, database: "paperclip",
  user: "paperclip", password: "paperclip", // embedded server's loopback defaults
  max: 1, connect_timeout: 2, onnotice: () => {},
  connection: { statement_timeout: 3000, default_transaction_read_only: "on" },
});

async function activity(tx) {
  const now = Date.now();
  const timers = await readIdleAgentTimerSchedule(tx, now);
  const [state] = await tx.execute(sql`
    SELECT
      EXISTS (SELECT FROM heartbeat_runs WHERE status IN ('queued','running')) AS busy,
      greatest((SELECT max(created_at) FROM activity_log),
               (SELECT max(updated_at) FROM heartbeat_runs)) AS last,
      (SELECT min(scheduled_retry_at) FROM heartbeat_runs
        JOIN companies ON companies.id = heartbeat_runs.company_id
        WHERE companies.status = 'active' AND heartbeat_runs.status = 'scheduled_retry') AS retry,
      (SELECT min(t.next_run_at) FROM routine_triggers t
        JOIN routines r ON r.id = t.routine_id AND r.company_id = t.company_id
        JOIN companies c ON c.id = r.company_id
        WHERE c.status = 'active' AND r.status = 'active'
          AND t.kind = 'schedule' AND t.enabled AND NOT t.archived
          AND t.cron_expression IS NOT NULL AND t.timezone IS NOT NULL) AS routine,
      (SELECT ${nextIssueMonitorAtSelectSql()} FROM issues
        JOIN companies ON companies.id = issues.company_id
        WHERE companies.status = 'active' AND issues.monitor_next_check_at IS NOT NULL
          AND issues.status IN ('in_progress','in_review') AND issues.assignee_user_id IS NULL
          AND issues.assignee_agent_id IS NOT NULL AND ${nextIssueMonitorWhereCondition()}
          AND NOT EXISTS (SELECT FROM heartbeat_runs h WHERE h.company_id = issues.company_id
            AND h.native_issue_id = issues.id AND h.runtime_mode = 'native'
            AND h.status IN ('queued','running','scheduled_retry'))) AS monitor
  `);
  const due = [...timers.deadlines, ...[state.retry, state.routine, state.monitor]
    .filter(at => at != null).map(at => new Date(at).getTime())];
  const last = state.last == null ? 0 : new Date(state.last).getTime();
  if (![last, ...due].every(Number.isFinite)) throw Error("Invalid activity timestamps");
  // An overdue timer or incomplete inspection must not let the workspace sleep.
  const busy = state.busy || timers.blocked || due.some(at => at <= now);
  return {
    busy, waiting: false, lastActivity: Math.floor((busy ? now : last) / 1000),
    nextScheduled: due.length ? Math.ceil(Math.min(...due) / 1000) : 0,
  };
}

try {
  const result = await drizzle(client).transaction(activity, {
    isolationLevel: "repeatable read", accessMode: "read only",
  });
  process.stdout.write(JSON.stringify(result));
} finally {
  await client.end();
}
