import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, render, screen, within } from "@testing-library/react";
import { OperationsArea } from "@/components/solana/ck/hub/operations";
import recorded from "./fixtures/hub.json";

// Where every figure of the efficiency view comes from. Each number of the answer gets a
// value no other one has, the formats are switched off, and each value found on the page is
// written as its place in the answer: a figure under another name is another line here. A
// number that stands as such was worked out by the page.
vi.mock("next/navigation", () => ({
  usePathname: () => "/solana/intelligence",
  useRouter: () => ({ push: vi.fn(), replace: vi.fn() }),
  useSearchParams: () => new URLSearchParams("view=betrieb"),
}));
const raw = vi.hoisted(
  () => (value: number | string | null | undefined) =>
    value === null || value === undefined
      ? "–"
      : `‹${Number(Number(value).toFixed(6))}›`,
);
vi.mock("@/lib/cockpit", async (load) => ({
  ...(await load<object>()),
  num: raw,
}));
vi.mock("@/lib/signals", async (load) => ({
  ...(await load<object>()),
  span: raw,
  atLeast: raw,
  atMost: raw,
}));
vi.mock("@/lib/strategy", async (load) => ({
  ...(await load<object>()),
  share: raw,
  shareAtLeast: raw,
}));

type Tree = { [key: string]: unknown };
const places = new Map<string, string>();

function distinct(value: unknown, at: string): unknown {
  if (typeof value === "number") {
    const own = places.size + 1;
    const made = value > 0 && value < 1 ? 0.1 + own / 100_000 : 1_000_000 + own;
    places.set(String(Number(made.toFixed(6))), at);
    return made;
  }
  if (Array.isArray(value)) {
    const names = value.map(
      (item: Tree | null) => item?.key ?? item?.strategy ?? item?.source,
    );
    return value.map((item, n) => {
      const own = names[n];
      const only =
        typeof own === "string" && names.filter((x) => x === own).length === 1;
      return distinct(item, `${at}[${only ? own : n}]`);
    });
  }
  if (value && typeof value === "object")
    return Object.fromEntries(
      Object.entries(value).map(([key, item]) => [
        key,
        distinct(item, at ? `${at}.${key}` : key),
      ]),
    );
  return value;
}

const LINE = /^(TR|P|H\d|LI|DT|DD|SECTION|ARTICLE|FIGURE|DIV|TABLE)$/;

function written(node: Node): string {
  if (node.nodeType === Node.TEXT_NODE) return node.textContent ?? "";
  const inside = [...node.childNodes].map(written).join("");
  const name = (node as Element).tagName;
  if (name === "TD" || name === "TH") return `${inside} | `;
  if (name === "SMALL") return ` (${inside})`;
  return LINE.test(name) ? `\n${inside}\n` : inside;
}

const told = (root: Element) =>
  written(root)
    .replace(/‹([^›]*)›/g, (_, value: string) =>
      places.has(value) ? `{${places.get(value)}}` : value,
    )
    .split("\n")
    .map((line) =>
      line
        .replace(/\s+/g, " ")
        .replace(/( \|)+ ?$/, "")
        .trim(),
    )
    .filter(Boolean)
    .join("\n");

let answer: Tree;

beforeEach(() => {
  places.clear();
  const whole = structuredClone(recorded) as unknown as Record<string, Tree>;
  // The period is compared with the one asked for and not shown: it stays what it is.
  const { hours, ...figures } = whole.efficiency;
  answer = { ...(distinct(figures, "") as Tree), hours };
  vi.spyOn(Number.prototype, "toLocaleString").mockImplementation(function (
    this: number,
  ) {
    return raw(Number(this));
  });
  vi.stubGlobal("localStorage", {
    getItem: () => null,
    setItem: () => undefined,
    removeItem: () => undefined,
  });
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: string) =>
      Response.json(
        input.includes("intelligence/efficiency")
          ? answer
          : (whole[input.split("?")[0].split("/").pop()!] ?? whole.hub),
      ),
    ),
  );
});
afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

describe("Effizienz, Herkunft jeder Zahl", () => {
  it("zeigt jeden Wert an dem Platz, der nach ihm heißt", async () => {
    render(<OperationsArea />);
    const box = (await screen.findByText("Effizienz der Beobachtung")).closest(
      "section",
    )!;
    await within(box).findByText("Vergleichsgruppe");
    expect(told(box)).toMatchSnapshot();
  });
});
