import { useCallback, useEffect, useState } from "react";
import { RefreshCw, Sparkles } from "lucide-react";
import { api } from "../api";
import type { SkillInfo } from "../types";

interface SkillsPanelProps {
  onToast: (level: "info" | "warn" | "error", msg: string) => void;
  onSkillsLoaded?: (skills: SkillInfo[]) => void;
}

/**
 * Installed skills, straight from GET /api/skills. Rose can also
 * create and install skills herself — just ask her in chat
 * (“create a skill for …” / “install this skill from GitHub: …”).
 */
export function SkillsPanel({ onToast, onSkillsLoaded }: SkillsPanelProps) {
  const [skills, setSkills] = useState<SkillInfo[]>([]);
  const [errors, setErrors] = useState<Record<string, string>>({});
  const [loading, setLoading] = useState(true);
  const [refreshing, setRefreshing] = useState(false);

  const load = useCallback(
    async (refresh = false) => {
      try {
        const data = refresh ? await api.refreshSkills() : await api.listSkills();
        setSkills(data.skills || []);
        setErrors(data.errors || {});
        onSkillsLoaded?.(data.skills || []);
      } catch (e) {
        onToast("error", e instanceof Error ? e.message : String(e));
      } finally {
        setLoading(false);
        setRefreshing(false);
      }
    },
    [onToast, onSkillsLoaded]
  );

  useEffect(() => {
    void load();
  }, [load]);

  return (
    <div className="settings-section-body">
      <div className="section-head-row">
        <p className="section-note">
          {loading
            ? "Loading skills…"
            : `${skills.length} skill${skills.length === 1 ? "" : "s"} installed. Ask Rose in chat to create a new one or install one from GitHub.`}
        </p>
        <button
          type="button"
          className="btn btn-ghost"
          disabled={refreshing}
          onClick={() => {
            setRefreshing(true);
            void load(true);
          }}
        >
          <RefreshCw size={14} className={refreshing ? "spin" : ""} />
          Refresh
        </button>
      </div>

      {Object.entries(errors).map(([name, error]) => (
        <div key={name} className="settings-warning">
          Skill “{name}” could not load: {error}
        </div>
      ))}

      <div className="settings-group glass">
        {skills.length === 0 && !loading ? (
          <div className="settings-row">
            <span className="settings-row-label">No skills found</span>
          </div>
        ) : (
          skills.map((skill) => (
            <div key={skill.name} className="settings-row skill-row">
              <span className="settings-row-icon">
                <Sparkles size={15} />
              </span>
              <div className="settings-row-text">
                <span className="settings-row-label">{skill.name}</span>
                <span className="settings-row-sub">
                  {skill.description || skill.source}
                  {skill.usage?.activations
                    ? ` · used ${skill.usage.activations}×`
                    : ""}
                </span>
              </div>
              <span className={`settings-row-value ${skill.eligible ? "value-ok" : "value-warn"}`}>
                {skill.eligible ? "Ready" : skill.ineligibleReason || "Unavailable"}
              </span>
            </div>
          ))
        )}
      </div>
    </div>
  );
}
