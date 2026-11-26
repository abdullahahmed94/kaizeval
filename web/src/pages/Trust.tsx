import { Fragment, useEffect, useRef, useState, type FormEvent } from "react";

import { useSession } from "../auth";
import { isActive, JobProgress } from "../components/JobProgress";
import {
  Badge, Card, ConfirmDialog, Empty, ErrorNote, Field, Loading, Notice, PageHeader, Stat, StatusBadge, SyntheticBadge,
  TableWrap, When,
} from "../components/ui";
import { formatPercent, humanize } from "../format";
import { useAction, useLoad } from "../hooks";
import type { CalibrationRun, GoldenImportResult, GoldenSet, JudgeCalibration } from "../types";

export const JUDGE_TONE: Record<string, "ok" | "warn" | "bad" | "neutral"> = {
  calibrated: "ok", unreliable: "bad", insufficient_evidence: "warn", not_calibrated: "neutral",
};

function interval(range: [number, number] | null | undefined): string {
  return range ? `${formatPercent(range[0])} to ${formatPercent(range[1])}` : "—";
}

function ImportGolden({ onImported }: { onImported: () => void }) {
  const { api } = useSession();
  const input = useRef<HTMLInputElement>(null);
  const [file, setFile] = useState<File | null>(null);
  const [name, setName] = useState("");
  const [result, setResult] = useState<GoldenImportResult | null>(null);
  const action = useAction();

  const submit = (event: FormEvent) => {
    event.preventDefault();
    if (!file) return;
    void action.run(async () => {
      setResult(await api.importGoldenSet(file, name.trim() || undefined));
      setFile(null);
      setName("");
      if (input.current) input.current.value = "";
      onImported();
    });
  };
  const skipped = Object.entries(result?.import.skipped ?? {});

  return (
    <Card title="Import labelled answers">
      <p className="muted">
        A golden set is a file of agent answers that people have already judged. One row per answer, with the columns{" "}
        <code>question</code>, <code>agent_answer</code> and <code>human_verdict</code> (pass, fail or partial).
        Optional: <code>expected_answer</code>, <code>human_score</code>, <code>severity</code>, <code>category</code>,{" "}
        <code>evidence</code>, <code>notes</code>.
      </p>
      <form onSubmit={submit} className="form">
        <div className="form-grid">
          <Field label="File" hint="CSV, JSON or JSONL.">
            <input ref={input} type="file" accept=".csv,.jsonl,.ndjson,.json" required
              onChange={(event) => setFile(event.target.files?.[0] ?? null)} />
          </Field>
          <Field label="Name (optional)" hint="Defaults to the file name.">
            <input type="text" value={name} onChange={(event) => setName(event.target.value)} maxLength={200} />
          </Field>
        </div>
        <ErrorNote error={action.error} />
        <div className="button-row">
          <button type="submit" className="btn btn-primary" disabled={action.busy || !file}>
            {action.busy ? "Importing…" : "Import"}
          </button>
        </div>
      </form>
      {result && (
        <Notice tone="ok" title={`Imported ${result.import.imported} answer(s) into "${result.golden_set.name}"`}>
          <p>
            {result.import.human_labelled} labelled by people ({result.import.human_pass} accepted,{" "}
            {result.import.human_fail} rejected)
            {result.import.model_labelled > 0 && `; ${result.import.model_labelled} labelled by a model, which do not count as evidence`}.
            {result.import.without_reference > 0 && ` ${result.import.without_reference} have no reference answer, key facts or evidence: a judge cannot be measured on them, so calibration leaves them out.`}
            {skipped.length > 0 && ` Skipped: ${skipped.map(([why, count]) => `${count} with ${why}`).join(", ")}.`}
          </p>
        </Notice>
      )}
    </Card>
  );
}

function JudgeCard({ judge }: { judge: JudgeCalibration }) {
  const [open, setOpen] = useState(false);
  const variants = Object.entries(judge.consistency ?? {});
  const disagreements = judge.disagreements ?? [];
  return (
    <section className="judge">
      <h4>
        {humanize(judge.role)} <span className="muted">({judge.model})</span>{" "}
        <Badge tone={JUDGE_TONE[judge.status] ?? "neutral"}>{humanize(judge.status)}</Badge>{" "}
        {judge.synthetic && <SyntheticBadge />}
      </h4>
      <ul className="caveats">
        {judge.reasons.map((reason, index) => <li key={index}>{reason}</li>)}
      </ul>
      <div className="stat-row">
        <Stat label="Agrees with people" value={formatPercent(judge.agreement)}
          note={`95% interval ${interval(judge.agreement_ci95)}, ${judge.items} answers`} />
        <Stat label="Accepted what people rejected" value={`${judge.false_pass} of ${judge.human_fail}`}
          note={judge.false_pass_rate === null ? "no rejected answers in the set" : `${formatPercent(judge.false_pass_rate)} (interval ${interval(judge.false_pass_ci95)})`} />
        <Stat label="Rejected what people accepted" value={`${judge.false_fail} of ${judge.human_pass}`}
          note={judge.false_fail_rate === null ? "no accepted answers in the set" : formatPercent(judge.false_fail_rate)} />
        <Stat label="High-severity misses" value={judge.critical_missed} />
        <Stat label="Agreement beyond chance" value={judge.kappa === null ? "—" : judge.kappa.toFixed(2)} note="Cohen's kappa" />
      </div>
      {variants.length > 0 && (
        <TableWrap>
          <table className="data">
            <thead>
              <tr><th>Same answer, changed only on the surface</th><th>Verdicts that changed</th><th>95% interval</th><th>Mean score shift</th></tr>
            </thead>
            <tbody>
              {variants.map(([kind, data]) => (
                <tr key={kind}>
                  <td>{data.description}</td>
                  <td className="num">{data.flips} of {data.items} ({formatPercent(data.flip_rate)})</td>
                  <td className="num">{interval(data.flip_ci95)}</td>
                  <td className="num">{data.mean_score_shift === null ? "—" : data.mean_score_shift.toFixed(2)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </TableWrap>
      )}
      {disagreements.length > 0 && (
        <>
          <button type="button" className="btn btn-small" aria-expanded={open} onClick={() => setOpen(!open)}>
            {open ? "Hide" : "Show"} the {disagreements.length} answer(s) where it differs from people
          </button>
          {open && (
            <TableWrap>
              <table className="data">
                <thead><tr><th>Row</th><th>People</th><th>Judge</th><th>Judge score</th><th>Judge's reason</th></tr></thead>
                <tbody>
                  {disagreements.map((item) => (
                    <tr key={item.item_id}>
                      <td className="num">{item.position + 1}</td>
                      <td>{item.human_verdict}</td>
                      <td>{item.judge_verdict}</td>
                      <td className="num">{item.judge_score.toFixed(2)}</td>
                      <td>{item.rationale}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </TableWrap>
          )}
        </>
      )}
    </section>
  );
}

function Calibration({ runId, listStatus, onSettled }: { runId: string; listStatus: string; onSettled: () => void }) {
  const { api } = useSession();
  const run = useLoad(() => api.calibrationRun(runId), [api, runId]);
  const status = run.data?.status;
  // The list may still say "running" for a run that has finished in the meantime: refresh it once.
  useEffect(() => {
    if (status && !isActive(status) && isActive(listStatus)) onSettled();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [status, listStatus]);
  if (run.loading && !run.data) return <Loading />;
  if (!run.data) return <ErrorNote error={run.error} />;
  const data: CalibrationRun = run.data;
  return (
    <>
      {data.job_id && isActive(data.status) && (
        <JobProgress jobId={data.job_id} label="Calibrating the judges" onSettled={() => { run.reload(); onSettled(); }} />
      )}
      {data.error && <Notice tone="warn" title="The calibration did not finish">{data.error}</Notice>}
      {data.result?.judges.map((judge) => <JudgeCard key={judge.role} judge={judge} />)}
      {data.result && (
        <ul className="caveats">
          {data.result.excluded_model_labelled > 0 && (
            <li>{data.result.excluded_model_labelled} answer(s) labelled by a model were left out.</li>
          )}
          {data.result.caveats.map((caveat, index) => <li key={index}>{caveat}</li>)}
        </ul>
      )}
    </>
  );
}

export function TrustPage() {
  const { api, can } = useSession();
  const sets = useLoad(() => api.goldenSets(), [api]);
  const runs = useLoad(() => api.calibrationRuns(), [api]);
  const start = useAction();
  const remove = useAction();
  const [open, setOpen] = useState<string | null>(null);
  const [deleting, setDeleting] = useState<GoldenSet | null>(null);

  const reloadAll = () => { sets.reload(); runs.reload(); };
  const calibrate = (golden: GoldenSet) => void start.run(async () => {
    const started = await api.startCalibration(golden.id);
    setOpen(started.calibration_run.id);
    runs.reload();
  });
  const latest = (goldenId: string) => runs.data?.items.find((run) => run.golden_set_id === goldenId);

  return (
    <>
      <PageHeader title="Trust"
        subtitle="Two model reviewers that agree can both be wrong. Here you measure each reviewer against answers that people have judged." />
      {sets.loading && !sets.data ? <Loading /> : (
        <Card title="Golden sets">
          <ErrorNote error={sets.error ?? runs.error ?? start.error ?? remove.error} />
          {sets.data && sets.data.items.length === 0 ? (
            <Empty title="No golden set yet.">
              Until the reviewers are compared with human labels, every model-reviewed result is reported as
              "insufficient evidence". Import labelled answers below to change that.
            </Empty>
          ) : (
            <TableWrap>
              <table className="data">
                <thead>
                  <tr><th>Name</th><th>Answers labelled by people</th><th>Imported</th><th>Last calibration</th><th></th></tr>
                </thead>
                <tbody>
                  {sets.data?.items.map((golden) => {
                    const run = latest(golden.id);
                    return (
                      <Fragment key={golden.id}>
                        <tr>
                          <td>{golden.name}</td>
                          <td className="num">{golden.human_items}{golden.items > golden.human_items ? ` (of ${golden.items})` : ""}</td>
                          <td><When value={golden.created_at} /></td>
                          <td>
                            {run ? (
                              <>
                                <StatusBadge status={run.status} />{" "}
                                {run.result?.judges.map((judge) => (
                                  <Badge key={judge.role} tone={JUDGE_TONE[judge.status] ?? "neutral"} title={humanize(judge.role)}>
                                    {humanize(judge.status)}
                                  </Badge>
                                ))}
                              </>
                            ) : <span className="muted">never</span>}
                          </td>
                          <td className="actions">
                            {run && (
                              <button type="button" className="btn btn-small" aria-expanded={open === run.id}
                                onClick={() => setOpen(open === run.id ? null : run.id)}>
                                {open === run.id ? "Hide result" : "Show result"}
                              </button>
                            )}
                            {can("editor") && (
                              <button type="button" className="btn" disabled={start.busy} onClick={() => calibrate(golden)}>
                                {run ? "Calibrate again" : "Calibrate judges"}
                              </button>
                            )}
                            {can("owner") && (
                              <button type="button" className="btn btn-small" onClick={() => setDeleting(golden)}>Delete</button>
                            )}
                          </td>
                        </tr>
                        {run && open === run.id && (
                          <tr><td colSpan={5}><Calibration runId={run.id} listStatus={run.status} onSettled={reloadAll} /></td></tr>
                        )}
                      </Fragment>
                    );
                  })}
                </tbody>
              </table>
            </TableWrap>
          )}
        </Card>
      )}
      {can("editor") ? <ImportGolden onImported={reloadAll} />
        : <p className="muted small">Only editors and owners can import golden sets and calibrate judges.</p>}
      <Card title="How to read this">
        <ul className="caveats">
          <li><strong>Calibrated</strong>: on these answers the reviewer agrees with people often enough, misses no high-severity failure, and does not change its verdict when the answer is only reworded on the surface.</li>
          <li><strong>Unreliable</strong>: one of those three failed. Results reviewed by it are sent to human review.</li>
          <li><strong>Insufficient evidence</strong>: too few human-labelled answers to say either way (30 by default).</li>
          <li>The limits are defaults, not universal truths. A calibration holds for material that resembles the golden set: same domain, language and kind of mistakes.</li>
        </ul>
      </Card>
      <ConfirmDialog open={deleting !== null} title="Delete this golden set?" confirmLabel="Delete" danger busy={remove.busy}
        onCancel={() => setDeleting(null)}
        onConfirm={() => void remove.run(async () => {
          if (deleting) await api.deleteGoldenSet(deleting.id);
          setDeleting(null);
          reloadAll();
        })}>
        Its labelled answers and calibration results are removed. Evaluation runs keep their scores, and results reviewed by
        these judges go back to "insufficient evidence".
      </ConfirmDialog>
    </>
  );
}
