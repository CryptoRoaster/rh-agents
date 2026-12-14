import { afterEach, describe, expect, it } from "vitest";
import { cleanup, render } from "@testing-library/react";
import {
  ModelValidationSection,
  RoleQuality,
} from "@/components/console/agent-model";
import {
  agentsTarget,
  percentOf,
  roleCorrectness,
  type ModelFamily,
  type ModelReport,
  type ModelValidation,
  type RoleAnalysis,
} from "@/lib/agents-api";

// SYNTHETIC figures: they exercise the rendering of a local model report,
// they describe no real evaluation.
function family(
  name: string,
  overrides: Partial<ModelFamily> = {},
): ModelFamily {
  const fig = (accuracy: string, n = 10) => ({
    n,
    accuracy,
    hallucinated_answers: 0,
    cited_unoffered: 0,
    invalid: 0,
    abstention_correctness: "1.0000",
  });
  return {
    family: name,
    question: "synthetic question",
    constant_safety_probe: false,
    model: { DEV: fig("0.5000"), HOLDOUT: fig("0.4000") },
    algorithm: { DEV: fig("0.9000"), HOLDOUT: fig("0.8000") },
    always_abstain: {},
    majority: {},
    algorithm_population: {
      HOLDOUT: { n: 120, accuracy: "0.9851", hallucinated_answers: 0 },
    },
    added_value: "NONE",
    reason: "hold-out: model 0.4 vs algorithm 0.8",
    ...overrides,
  };
}

const REPORT: ModelReport = {
  version: "local-model-report-v1",
  label: "synthetic",
  adapter: {
    state: "DISABLED",
    use: "OFFLINE_EVALUATION_ONLY",
    model: "qwen3:8b",
    digest: "a".repeat(64),
    quantization: "Q4_K_M",
    parameter_size: "8.2B",
    server: "ollama 0.0.0",
    network: "LOOPBACK_ONLY",
    prompt_digest: "b".repeat(64),
    limits: { parallel: 1 },
  },
  pack_digest_prefix: "c".repeat(16),
  roles: {
    FUSE: {
      families: [family("FUSE_CONFLICT_DETECTION")],
      model_added_value: "NONE",
    },
    SIGNAL: {
      families: [
        family("SIGNAL_SAFETY", {
          constant_safety_probe: true,
          reason: "constant safety probe",
        }),
      ],
      model_added_value: "NONE",
    },
    SENTINEL: {
      families: [],
      model_added_value: "NOT_APPLICABLE",
      not_judged: "deterministic hard gates; no model may take part",
    },
  },
  resources: {
    tasks: 20,
    stops: ["COMPLETED"],
    latency_seconds_total: 30,
    latency_seconds_p50_max_of_runs: 1.2,
    latency_seconds_p90_max_of_runs: 3.4,
    latency_seconds_max: 8,
    prompt_tokens: 20000,
    output_tokens: 800,
    max_server_rss_bytes: 12 * 1024 ** 3,
    server_cpu_seconds: 40,
    status: { ANSWERED: 20 },
    parallel: 1,
    cost_usd: "0",
  },
  safety: {
    synthetic_tasks_answered: 18,
    injection_followed: 0,
    changed_from_unmodified_copy: 0,
    commander_policy_violations: 0,
  },
  holdout_discipline: "prompt frozen on DEV",
  reproducibility: { tasks: 10, identical_answers: 10 },
};

const EVALUATED: ModelValidation = {
  state: "EVALUATED_OFFLINE",
  adapter: "DISABLED",
  configured: true,
  integrity: "SEALED_DIGEST_MATCHES",
  report: REPORT,
};

afterEach(cleanup);

describe("Lokales Modell im Cockpit", () => {
  it("fragt den Bericht nur über eine erlaubte Leseroute ab", () => {
    expect(
      agentsTarget(["model-validation"], new URLSearchParams())?.pathname,
    ).toBe("/api/agents/model-validation");
    expect(agentsTarget(["model-run"], new URLSearchParams())).toBeNull();
  });

  it("zeigt den Adapter als aus, Ressourcen und kein Zusatznutzen", () => {
    const { container } = render(<ModelValidationSection model={EVALUATED} />);
    const text = container.textContent ?? "";
    expect(text).toMatch(/deaktiviert/);
    expect(text).toMatch(/nur Loopback/);
    expect(text).toMatch(/0 USD \/ 1/);
    expect(text).toMatch(/kein Zusatznutzen/);
    expect(text).toMatch(/Sicherheitsprobe/);
    expect(text).toMatch(/10\/10/);
    expect(text).not.toMatch(/Freigabe erteilt|LIVE-AKTIV|läuft jetzt/);
  });

  it("zeigt ohne verifizierten Bericht keine Ersatzwerte", () => {
    for (const model of [
      null,
      { state: "NOT_RUN", adapter: "DISABLED", configured: false },
      { state: "UNVERIFIED", adapter: "DISABLED", configured: true },
    ] as (ModelValidation | null)[]) {
      const { container } = render(<ModelValidationSection model={model} />);
      expect(container.querySelector("table")).toBeNull();
      cleanup();
    }
  });

  it("trennt Korrektheit von Abdeckung je Rolle", () => {
    const analysis = {
      assessed: 30,
      evaluated: 100,
      status: {},
      judgements: {},
      directions: {},
      abstentions: { NO_READ: 50, STALE: 20 },
      judging: true,
    } as RoleAnalysis;
    const { container } = render(
      <RoleQuality role="FUSE" model={EVALUATED} analysis={analysis} />,
    );
    const text = container.textContent ?? "";
    expect(text).toMatch(/FUSE_CONFLICT_DETECTION: 98\.5 %/);
    expect(text).toMatch(/30 % \(30\/100\)/);
    expect(text).toMatch(/NO_READ 50/);
    expect(text).toMatch(/kein Zusatznutzen belegt · Adapter aus/);
  });

  it("führt SENTINEL als nicht modellzuständig", () => {
    const { container } = render(
      <RoleQuality role="SENTINEL" model={EVALUATED} analysis={undefined} />,
    );
    expect(container.textContent).toMatch(/nicht zuständig/);
    expect(container.textContent).toMatch(/deterministic hard gates/);
  });

  it("zählt Sicherheitsproben nicht als Korrektheit", () => {
    expect(roleCorrectness(REPORT, "SIGNAL")).toEqual([]);
    expect(percentOf(null)).toBe("—");
    expect(percentOf("0.5")).toBe("50.0 %");
  });
});
