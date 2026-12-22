import { GitHubLink } from "@/components/ExternalLink";
import { Icon } from "@/components/Icon";
import type { Schemas } from "@/lib/api/client";
import { ago, shortSha } from "@/lib/format";

type WaitingRun = Schemas["WaitingRun"];

/** Failed runs the daily limit held back. They start on their own once the 24-hour window
 * has room (checked every 5 minutes), so nothing is lost while the limit is reached. */
export function WaitingRuns({ runs, now }: { runs: WaitingRun[]; now: number }) {
  if (runs.length === 0) return null;
  return (
    <section className="bf-banner bf-banner-warning" role="status" aria-label="Waiting runs">
      <Icon name="clock" size={18} />
      <div style={{ display: "grid", gap: 8, width: "100%" }}>
        <div>
          <b>Daily limit reached</b>
          <div className="bf-cap" style={{ color: "var(--ink)" }}>
            {runs.length} failed run{runs.length === 1 ? " is" : "s are"} waiting. They start
            automatically as soon as the 24-hour limit allows, oldest first.
          </div>
        </div>
        <ul style={{ margin: 0, paddingLeft: 18, display: "grid", gap: 4 }}>
          {runs.map((run) => (
            <li key={run.id} className="bf-cap" style={{ color: "var(--ink)" }}>
              <b>{run.repository}</b>
              {" · "}
              {run.workflow_name || "CI"} on {run.branch || "?"}
              {run.commit_sha ? ` at ${shortSha(run.commit_sha)}` : ""}
              {" · "}
              <GitHubLink href={`https://github.com/${run.repository}/actions/runs/${run.workflow_run_id}`}>
                run {run.workflow_run_id}
              </GitHubLink>
              {" · waiting since "}
              {ago(run.created_at, now)}
              <div className="bf-muted">{run.reason}</div>
            </li>
          ))}
        </ul>
      </div>
    </section>
  );
}
