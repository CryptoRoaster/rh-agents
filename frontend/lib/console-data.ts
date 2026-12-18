// The ten roles' names, labels, colours and kinds for the console. No figure:
// every operational number on the dashboard comes from a pilot's own data.
export type Tone =
  "blue" | "green" | "red" | "orange" | "purple" | "cyan" | "pink" | "slate";
export type AgentName =
  | "ORBIT"
  | "SENTINEL"
  | "VECTOR"
  | "PULSE"
  | "SIGNAL"
  | "ATLAS"
  | "ANCHOR"
  | "FUSE"
  | "LEDGER"
  | "COMMANDER";
export interface ConsoleAgent {
  name: AgentName;
  role: string;
  tone: Tone;
  kind: "specialist" | "service" | "control";
}
export const consoleAgents: ConsoleAgent[] = [
  {
    name: "ORBIT",
    role: "Marktscout",
    tone: "blue",
    kind: "specialist",
  },
  {
    name: "SENTINEL",
    role: "Risiko-Firewall",
    tone: "red",
    kind: "service",
  },
  {
    name: "VECTOR",
    role: "Trade-Setup",
    tone: "orange",
    kind: "specialist",
  },
  {
    name: "PULSE",
    role: "Trigger-Monitor",
    tone: "green",
    kind: "specialist",
  },
  {
    name: "SIGNAL",
    role: "Stimmung",
    tone: "purple",
    kind: "specialist",
  },
  {
    name: "ATLAS",
    role: "On-Chain-Analyse",
    tone: "cyan",
    kind: "specialist",
  },
  {
    name: "ANCHOR",
    role: "Liquidität / Ausführung",
    tone: "orange",
    kind: "specialist",
  },
  {
    name: "FUSE",
    role: "Evidenz-Fusion",
    tone: "pink",
    kind: "specialist",
  },
  {
    name: "LEDGER",
    role: "Buchhaltung",
    tone: "slate",
    kind: "service",
  },
  {
    name: "COMMANDER",
    role: "Orchestrierung",
    tone: "purple",
    kind: "control",
  },
];
