import type { ReactNode } from "react";
import {
  Brain,
  CalendarClock,
  ChevronLeft,
  ChevronRight,
  Cpu,
  Database,
  Info,
  KeyRound,
  ListChecks,
  Mic,
  Network,
  Palette,
  ScrollText,
  Sparkles,
  Wrench,
} from "lucide-react";

export type SettingsSection =
  | "voice"
  | "skills"
  | "tools"
  | "memory"
  | "schedules"
  | "model"
  | "appearance"
  | "logs"
  | "about"
  | "agents"
  | "goals"
  | "vault"
  | "agentlink";

interface SectionDef {
  id: SettingsSection;
  label: string;
  sub: string;
  icon: typeof Mic;
}

const MAIN_SECTIONS: SectionDef[] = [
  { id: "voice", label: "Voice", sub: "Live voice, microphone, wake word", icon: Mic },
  { id: "skills", label: "Skills", sub: "What Rose knows how to do", icon: Sparkles },
  { id: "tools", label: "Tools & MCP", sub: "Browser, desktop HUD, MCP servers", icon: Wrench },
  { id: "memory", label: "Memory", sub: "Notes, files and search index", icon: Database },
  { id: "schedules", label: "Schedules", sub: "Automations that run on time", icon: CalendarClock },
  { id: "model", label: "Model & API", sub: "Providers, models and API keys", icon: Cpu },
  { id: "vault", label: "Password Vault", sub: "Saved logins & autofill", icon: KeyRound },
  { id: "agentlink", label: "Agent Link", sub: "Let your other agents connect (Tailscale)", icon: Network },
  { id: "appearance", label: "Appearance", sub: "Theme and interface style", icon: Palette },
  { id: "logs", label: "Logs", sub: "What Rose has been doing", icon: ScrollText },
  { id: "about", label: "About & Updates", sub: "Version and update status", icon: Info },
];

const WORKSPACE_SECTIONS: SectionDef[] = [
  { id: "agents", label: "Agents & Tasks", sub: "Spawned workers and task runs", icon: ListChecks },
  { id: "goals", label: "Goals & Intelligence", sub: "Plans, goals and what Rose learned", icon: Brain },
];

export const SECTION_LABELS: Record<SettingsSection, string> = Object.fromEntries(
  [...MAIN_SECTIONS, ...WORKSPACE_SECTIONS].map((s) => [s.id, s.label])
) as Record<SettingsSection, string>;

interface SettingsHomeProps {
  section: SettingsSection | null;
  updateAvailable: boolean;
  onOpenSection: (section: SettingsSection | null) => void;
  children: ReactNode;
}

/**
 * iPhone-Settings-style clean grouped list: one thing per line,
 * lots of breathing space, nothing messy. Tapping a row opens that
 * section; everything that is not chat/home lives here.
 */
export function SettingsHome({ section, updateAvailable, onOpenSection, children }: SettingsHomeProps) {
  if (section) {
    return (
      <div className="settings-page">
        <button type="button" className="settings-back" onClick={() => onOpenSection(null)}>
          <ChevronLeft size={16} /> Settings
        </button>
        <h1 className="settings-title">{SECTION_LABELS[section]}</h1>
        {children}
      </div>
    );
  }

  const renderGroup = (defs: SectionDef[]) => (
    <div className="settings-group glass">
      {defs.map(({ id, label, sub, icon: Icon }) => (
        <button key={id} type="button" className="settings-row settings-row-btn" onClick={() => onOpenSection(id)}>
          <span className="settings-row-icon">
            <Icon size={16} />
          </span>
          <span className="settings-row-text">
            <span className="settings-row-label">{label}</span>
            <span className="settings-row-sub">{sub}</span>
          </span>
          {id === "about" && updateAvailable && (
            <span className="update-dot" title="An update is available" />
          )}
          <ChevronRight size={16} className="settings-row-chevron" />
        </button>
      ))}
    </div>
  );

  return (
    <div className="settings-page">
      <h1 className="settings-title">Settings</h1>
      {renderGroup(MAIN_SECTIONS)}
      <div className="settings-group-label">Workspace</div>
      {renderGroup(WORKSPACE_SECTIONS)}
    </div>
  );
}
