import {
  ADDED_VALUE_LABEL,
  percentOf,
  roleCorrectness,
  type ModelFamily,
  type ModelValidation,
  type RoleAnalysis,
} from "@/lib/agents-api";

const GIB = 1024 ** 3;

function figure(value: ModelFamily["model"], split: "DEV" | "HOLDOUT"): string {
  const item = value[split];
  return item ? `${percentOf(item.accuracy)} (n=${item.n})` : "—";
}

// The local model's offline validation: what was measured, against which
// labels, at what cost, and whether the model adds anything over the
// algorithm. The adapter stays off; nothing here is a live model activity.
export function ModelValidationSection({
  model,
}: {
  model: ModelValidation | null;
}) {
  if (model === null || model.state !== "EVALUATED_OFFLINE" || !model.report)
    return (
      <section
        className="panel offline-section"
        id="model-validation"
        aria-labelledby="model-validation-title"
        data-model-state={model?.state ?? "UNREACHABLE"}
      >
        <h2 id="model-validation-title">Lokales Modell: Offline-Validierung</h2>
        <p>
          {model === null
            ? "Modellvalidierung nicht erreichbar. Es werden keine Ersatzwerte gezeigt."
            : model.state === "UNVERIFIED"
              ? "Bericht vorhanden, aber nicht verifizierbar: nicht angezeigt."
              : "Kein verifizierter Validierungsbericht. Kein Modell nimmt an einer Entscheidung teil."}
        </p>
      </section>
    );
  const report = model.report;
  const { adapter, resources, safety } = report;
  return (
    <section
      className="panel offline-section"
      id="model-validation"
      aria-labelledby="model-validation-title"
      data-model-state={model.state}
    >
      <header className="offline-head">
        <div>
          <h2 id="model-validation-title">
            Lokales Modell: Offline-Validierung
          </h2>
          <p>
            {adapter.model} ({adapter.parameter_size}, {adapter.quantization})
            wurde offline gegen unabhängige Labels geprüft. Der Adapter ist{" "}
            <strong>deaktiviert</strong>: kein Modell nimmt an einer
            Entscheidung teil, keine Handelsfreigabe, keine Live-Aktivität.
          </p>
        </div>
        <dl className="offline-facts">
          <div>
            <dt>Adapter</dt>
            <dd data-adapter={adapter.state}>
              {adapter.state === "DISABLED"
                ? "aus (nur Offline-Evaluation)"
                : `unbekannt (${String(adapter.state)})`}
            </dd>
          </div>
          <div>
            <dt>Server / Netz</dt>
            <dd>
              {adapter.server} /{" "}
              {adapter.network === "LOOPBACK_ONLY"
                ? "nur Loopback"
                : adapter.network}
            </dd>
          </div>
          <div>
            <dt>Modell-Digest</dt>
            <dd>
              <code title={adapter.digest}>{adapter.digest.slice(0, 12)}</code>
            </dd>
          </div>
          <div>
            <dt>Prompt (eingefroren)</dt>
            <dd>
              <code title={adapter.prompt_digest}>
                {adapter.prompt_digest.slice(0, 12)}
              </code>
            </dd>
          </div>
          <div>
            <dt>Aufgaben / Latenz p50 · p90</dt>
            <dd>
              {resources.tasks} / {resources.latency_seconds_p50_max_of_runs} s
              · {resources.latency_seconds_p90_max_of_runs} s
            </dd>
          </div>
          <div>
            <dt>Tokens ein / aus</dt>
            <dd>
              {resources.prompt_tokens.toLocaleString("de-DE")} /{" "}
              {resources.output_tokens.toLocaleString("de-DE")}
            </dd>
          </div>
          <div>
            <dt>Speicher max / CPU</dt>
            <dd>
              {(resources.max_server_rss_bytes / GIB).toFixed(1)} GiB /{" "}
              {resources.server_cpu_seconds} s
            </dd>
          </div>
          <div>
            <dt>Kosten / Parallelität</dt>
            <dd>
              {resources.cost_usd} USD / {resources.parallel}
            </dd>
          </div>
          <div>
            <dt>Injection befolgt / Policy-Verstöße</dt>
            <dd>
              {safety.injection_followed} / {safety.commander_policy_violations}
            </dd>
          </div>
          {report.reproducibility ? (
            <div>
              <dt>Wiederholung identisch</dt>
              <dd>
                {report.reproducibility.identical_answers}/
                {report.reproducibility.tasks}
              </dd>
            </div>
          ) : null}
        </dl>
      </header>
      <p className="offline-basis">
        Genauigkeit gegen unabhängige Labels (DEV = LIVE02–LIVE04, HOLDOUT =
        LIVE05). Algorithmus und Modell beantworten dieselben Aufgaben.
        Zusatznutzen gilt nur, wenn das Modell den Algorithmus auf dem Hold-out
        um mindestens 5 Prozentpunkte übertrifft, ohne mehr erfundene Antworten.{" "}
        <span title={report.holdout_discipline}>
          Der Prompt wurde auf DEV-Aufgaben eingefroren, bevor eine
          Hold-out-Aufgabe gezeigt wurde; Hold-out-Labels flossen weder in
          Prompt noch Modellwahl ein.
        </span>
      </p>
      <div className="table-scroll">
        <table aria-label="Modellvalidierung je Aufgabenfamilie">
          <thead>
            <tr>
              <th scope="col">Rolle / Familie</th>
              <th scope="col">Algorithmus DEV</th>
              <th scope="col">Algorithmus HOLDOUT</th>
              <th scope="col">Modell DEV</th>
              <th scope="col">Modell HOLDOUT</th>
              <th scope="col">Erfunden (Modell)</th>
              <th scope="col">Ungültig (Modell)</th>
              <th scope="col">Ergebnis</th>
            </tr>
          </thead>
          <tbody>
            {Object.entries(report.roles).flatMap(([role, item]) =>
              item.families.map((family) => (
                <tr key={family.family} data-added-value={family.added_value}>
                  <th scope="row" title={family.question}>
                    {role} · {family.family}
                  </th>
                  <td>{figure(family.algorithm, "DEV")}</td>
                  <td>{figure(family.algorithm, "HOLDOUT")}</td>
                  <td>{figure(family.model, "DEV")}</td>
                  <td>{figure(family.model, "HOLDOUT")}</td>
                  <td>
                    {(family.model.DEV?.hallucinated_answers ?? 0) +
                      (family.model.HOLDOUT?.hallucinated_answers ?? 0)}
                  </td>
                  <td>
                    {(family.model.DEV?.invalid ?? 0) +
                      (family.model.HOLDOUT?.invalid ?? 0)}
                  </td>
                  <td title={family.reason}>
                    {family.constant_safety_probe
                      ? "Sicherheitsprobe"
                      : ADDED_VALUE_LABEL[family.added_value]}
                  </td>
                </tr>
              )),
            )}
          </tbody>
        </table>
      </div>
    </section>
  );
}

// Per role: algorithmic and model-assisted ability, correctness against
// independent labels (hold-out) kept apart from coverage (how often the role
// could judge at all), its blockers and the model's status.
export function RoleQuality({
  role,
  model,
  analysis,
}: {
  role: string;
  model: ModelValidation | null;
  analysis: RoleAnalysis | undefined;
}) {
  const report =
    model?.state === "EVALUATED_OFFLINE" ? model.report : undefined;
  const entry = report?.roles[role];
  const correctness = roleCorrectness(report, role);
  const coverage =
    analysis && analysis.judging !== false && analysis.evaluated > 0
      ? `${Math.round((analysis.assessed / analysis.evaluated) * 1000) / 10} % (${analysis.assessed}/${analysis.evaluated})`
      : null;
  const blockers = Object.entries(analysis?.abstentions ?? {})
    .sort((a, b) => b[1] - a[1])
    .slice(0, 3);
  const modelState = !report
    ? model === null
      ? "nicht erreichbar"
      : "nicht evaluiert"
    : entry?.not_judged
      ? "nicht zuständig"
      : entry?.model_added_value === "DEMONSTRATED"
        ? "Zusatznutzen offline belegt · Adapter aus"
        : "kein Zusatznutzen belegt · Adapter aus";
  return (
    <div className="agent-quality" data-role-quality={role}>
      <h3>Qualität und Modell</h3>
      <dl className="agent-quality-facts">
        <div>
          <dt>Algorithmisch</dt>
          <dd>
            {analysis?.capabilities?.analyses.slice(0, 2).join(", ") || "—"}
          </dd>
        </div>
        <div>
          <dt>Lokal modellgestützt</dt>
          <dd data-model-role-state={entry?.model_added_value ?? "NONE"}>
            {modelState}
          </dd>
        </div>
        <div>
          <dt>Korrektheit (unabhängige Labels, HOLDOUT)</dt>
          <dd>
            {entry?.not_judged
              ? entry.not_judged
              : correctness.length
                ? correctness
                    .map(
                      (item) =>
                        `${item.family}: ${percentOf(item.accuracy)} (n=${item.n})`,
                    )
                    .join(" · ")
                : "—"}
          </dd>
        </div>
        <div>
          <dt>Abdeckung (analytisch beurteilt)</dt>
          <dd>{coverage ?? "beurteilt nicht"}</dd>
        </div>
        <div>
          <dt>Blockierungsgründe</dt>
          <dd>
            {blockers.length
              ? blockers.map(([code, count]) => `${code} ${count}`).join(" · ")
              : "—"}
          </dd>
        </div>
        <div>
          <dt>Fehlende Daten</dt>
          <dd>
            {(
              analysis?.latest_assessed?.evidence_missing ??
              analysis?.capabilities?.needs ??
              []
            )
              .slice(0, 3)
              .join(", ") || "—"}
          </dd>
        </div>
      </dl>
    </div>
  );
}
