import { useState } from "react";
import { Plug, Plus, RefreshCw, Trash2, Wrench, Zap } from "lucide-react";
import { api } from "../api";
import type { McpServerInfo, McpServersOverview, McpTemplateInfo } from "../types";

interface McpPanelProps {
  mcpServers?: McpServersOverview | null;
  onMcpUpdated: (ov: McpServersOverview) => void;
  onToast: (level: "info" | "warn" | "error", msg: string) => void;
}

export function McpPanel({ mcpServers, onMcpUpdated, onToast }: McpPanelProps) {
  const [busyId, setBusyId] = useState<string>("");
  const [showCustom, setShowCustom] = useState(false);
  const [expandedToolsId, setExpandedToolsId] = useState<string>("");
  const [name, setName] = useState("");
  const [transport, setTransport] = useState<"stdio" | "http">("stdio");
  const [command, setCommand] = useState("npx");
  const [argsText, setArgsText] = useState("-y @modelcontextprotocol/server-filesystem C:\\Users");
  const [url, setUrl] = useState("http://127.0.0.1:3001/mcp");
  const [envText, setEnvText] = useState("");

  const servers = mcpServers?.servers || [];
  const templates = mcpServers?.templates || [];
  const totalTools = mcpServers?.totalTools || 0;
  const connectedCount = servers.filter((s) => s.status === "connected").length;

  const refresh = async () => {
    setBusyId("__refresh__");
    try {
      const res = await api.listMcpServers();
      onMcpUpdated(res);
    } catch (e) {
      onToast("error", e instanceof Error ? e.message : String(e));
    } finally {
      setBusyId("");
    }
  };

  const applyTemplate = async (tpl: McpTemplateInfo) => {
    const id = tpl.id;
    setBusyId(`tpl:${id}`);
    try {
      if (tpl.envKeys && tpl.envKeys.length > 0) {
        // Pre-fill custom form so the user can enter required API token(s)
        setName(tpl.name);
        setTransport(tpl.transport);
        setCommand(tpl.command);
        setArgsText(tpl.args.join(" "));
        setEnvText(tpl.envKeys.map((k) => `${k}=`).join("\n"));
        setShowCustom(true);
        onToast("info", `Template loaded — paste ${tpl.envKeys.join(", ")} and click Save & Connect.`);
        return;
      }
      const res = await api.saveMcpServer({
        id: tpl.id,
        name: tpl.name,
        transport: tpl.transport,
        command: tpl.command,
        args: tpl.args,
        enabled: true,
        auto_connect: true,
        connect: true,
      });
      if (res.overview) onMcpUpdated(res.overview);
      const st = res.server?.status;
      if (st === "connected") {
        onToast("info", `MCP "${tpl.name}" connected (${res.server?.toolCount || 0} tools).`);
      } else {
        onToast("warn", `MCP "${tpl.name}" saved (${res.server?.error || st || "pending"}).`);
      }
    } catch (e) {
      onToast("error", e instanceof Error ? e.message : String(e));
    } finally {
      setBusyId("");
    }
  };

  const parseEnvLines = (raw: string): Record<string, string> => {
    const out: Record<string, string> = {};
    for (const line of raw.split(/\r?\n/)) {
      const trimmed = line.trim();
      if (!trimmed || trimmed.startsWith("#")) continue;
      const idx = trimmed.indexOf("=");
      if (idx > 0) {
        out[trimmed.slice(0, idx).trim()] = trimmed.slice(idx + 1).trim();
      }
    }
    return out;
  };

  const handleSaveCustom = async () => {
    if (!name.trim()) {
      onToast("warn", "Enter a server name first.");
      return;
    }
    setBusyId("__save__");
    try {
      const res = await api.saveMcpServer({
        name: name.trim(),
        transport,
        command: transport === "stdio" ? command.trim() : "",
        args: transport === "stdio" ? argsText.trim() : [],
        url: transport === "http" ? url.trim() : "",
        env: parseEnvLines(envText),
        enabled: true,
        auto_connect: true,
        connect: true,
      });
      if (res.overview) onMcpUpdated(res.overview);
      setShowCustom(false);
      setName("");
      setEnvText("");
      onToast(
        res.server?.status === "connected" ? "info" : "warn",
        res.server?.status === "connected"
          ? `Connected "${res.server.name}" (${res.server.toolCount} tools).`
          : `Saved "${res.server?.name || name}" (${res.server?.error || res.server?.status || "saved"}).`
      );
    } catch (e) {
      onToast("error", e instanceof Error ? e.message : String(e));
    } finally {
      setBusyId("");
    }
  };

  const handleToggle = async (srv: McpServerInfo) => {
    setBusyId(srv.id);
    try {
      const action = srv.status === "connected" ? "disconnect" : "connect";
      const res = await api.toggleMcpServer(srv.id, action);
      if (res.overview) onMcpUpdated(res.overview);
      if (!res.ok && res.error) onToast("error", res.error);
      else onToast("info", `${srv.name}: ${action}ed.`);
    } catch (e) {
      onToast("error", e instanceof Error ? e.message : String(e));
    } finally {
      setBusyId("");
    }
  };

  const handleDelete = async (srv: McpServerInfo) => {
    setBusyId(srv.id);
    try {
      const res = await api.deleteMcpServer(srv.id);
      if (res.overview) onMcpUpdated(res.overview);
      onToast("info", `Removed MCP "${srv.name}".`);
    } catch (e) {
      onToast("error", e instanceof Error ? e.message : String(e));
    } finally {
      setBusyId("");
    }
  };

  return (
    <div
      style={{
        border: "1px solid rgba(56, 189, 248, 0.22)",
        borderRadius: 12,
        padding: "10px 12px",
        marginBottom: 14,
        background: "rgba(15, 23, 42, 0.45)",
      }}
    >
      <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", gap: 8, marginBottom: 8 }}>
        <div style={{ display: "flex", alignItems: "center", gap: 7, fontSize: 12, fontWeight: 700, color: "#bae6fd" }}>
          <Plug size={14} />
          MCP Servers (Plug-and-Play Tools)
          <span className="pill-badge" style={{ fontSize: 10 }}>
            {connectedCount}/{servers.length} active · {totalTools} tools
          </span>
        </div>
        <div style={{ display: "flex", gap: 6 }}>
          <button
            type="button"
            className="btn btn-ghost"
            style={{ padding: "3px 8px", fontSize: 11 }}
            onClick={() => setShowCustom((v) => !v)}
          >
            <Plus size={12} />
            {showCustom ? "Hide Form" : "Add Server"}
          </button>
          <button
            type="button"
            className="btn btn-ghost"
            style={{ padding: "3px 8px", fontSize: 11 }}
            disabled={busyId === "__refresh__"}
            onClick={() => void refresh()}
            title="Refresh MCP server status"
          >
            <RefreshCw size={12} />
          </button>
        </div>
      </div>

      {/* 1-Click Templates */}
      {templates.length > 0 && (
        <div style={{ marginBottom: 8 }}>
          <div style={{ fontSize: 11, opacity: 0.72, marginBottom: 4 }}>1-Click MCP Templates:</div>
          <div style={{ display: "flex", flexWrap: "wrap", gap: 6 }}>
            {templates.map((tpl) => {
              const installed = servers.some((s) => s.id === tpl.id);
              return (
                <button
                  key={tpl.id}
                  type="button"
                  className="btn btn-ghost"
                  disabled={busyId === `tpl:${tpl.id}`}
                  onClick={() => void applyTemplate(tpl)}
                  title={tpl.description}
                  style={{
                    padding: "4px 9px",
                    fontSize: 11,
                    borderColor: installed ? "rgba(52, 211, 153, 0.4)" : undefined,
                  }}
                >
                  <Zap size={11} />
                  {busyId === `tpl:${tpl.id}` ? "Connecting..." : tpl.name}
                  {installed ? " ✓" : ""}
                </button>
              );
            })}
          </div>
        </div>
      )}

      {/* Custom Server Form */}
      {showCustom && (
        <div
          style={{
            border: "1px solid var(--border-subtle)",
            borderRadius: 9,
            padding: 10,
            marginBottom: 8,
            background: "rgba(2, 6, 23, 0.55)",
            display: "flex",
            flexDirection: "column",
            gap: 8,
          }}
        >
          <div className="grid-2" style={{ gap: 8 }}>
            <input
              className="field"
              value={name}
              onChange={(e) => setName(e.target.value)}
              placeholder="Server Name (e.g. GitHub, Notion)"
            />
            <select
              className="select-field"
              value={transport}
              onChange={(e) => setTransport(e.target.value === "http" ? "http" : "stdio")}
            >
              <option value="stdio">stdio (npx / python / uvx)</option>
              <option value="http">HTTP / Streamable MCP URL</option>
            </select>
          </div>
          {transport === "stdio" ? (
            <div className="grid-2" style={{ gap: 8 }}>
              <input
                className="field"
                value={command}
                onChange={(e) => setCommand(e.target.value)}
                placeholder="Command (npx, uvx, python)"
              />
              <input
                className="field"
                value={argsText}
                onChange={(e) => setArgsText(e.target.value)}
                placeholder="Args (-y @modelcontextprotocol/server-fetch)"
              />
            </div>
          ) : (
            <input
              className="field"
              value={url}
              onChange={(e) => setUrl(e.target.value)}
              placeholder="http://127.0.0.1:3001/mcp"
            />
          )}
          <textarea
            className="field"
            rows={2}
            value={envText}
            onChange={(e) => setEnvText(e.target.value)}
            placeholder={"Optional Env vars (one per line): GITHUB_PERSONAL_ACCESS_TOKEN=ghp_..."}
            style={{ fontFamily: "var(--font-mono)", fontSize: 11 }}
          />
          <div style={{ display: "flex", justifyContent: "flex-end", gap: 8 }}>
            <button
              type="button"
              className="btn btn-cyan"
              style={{ padding: "5px 12px", fontSize: 12 }}
              disabled={busyId === "__save__"}
              onClick={() => void handleSaveCustom()}
            >
              {busyId === "__save__" ? "Connecting..." : "Save & Connect MCP"}
            </button>
          </div>
        </div>
      )}

      {/* Server List */}
      {servers.length === 0 ? (
        <div style={{ fontSize: 11, opacity: 0.72 }}>
          No MCP servers added yet. Click any 1-click template above to give Rose instant tools without writing Python.
        </div>
      ) : (
        <div style={{ display: "flex", flexDirection: "column", gap: 6 }}>
          {servers.map((srv) => {
            const isConn = srv.status === "connected";
            const isErr = srv.status === "error";
            const expanded = expandedToolsId === srv.id;
            return (
              <div
                key={srv.id}
                style={{
                  border: "1px solid var(--border-subtle)",
                  borderRadius: 8,
                  padding: "7px 9px",
                  background: "rgba(255,255,255,0.02)",
                }}
              >
                <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", gap: 8, flexWrap: "wrap" }}>
                  <div style={{ display: "flex", alignItems: "center", gap: 7, minWidth: 0 }}>
                    <span
                      style={{
                        width: 7,
                        height: 7,
                        borderRadius: "50%",
                        background: isConn ? "#34d399" : isErr ? "#f87171" : "#94a3b8",
                        boxShadow: isConn ? "0 0 8px #34d399" : undefined,
                        flexShrink: 0,
                      }}
                    />
                    <span style={{ fontSize: 12, fontWeight: 600 }}>{srv.name}</span>
                    <span className="pill-badge" style={{ fontSize: 10 }}>
                      {srv.transport} · {srv.toolCount} tools
                    </span>
                    <span style={{ fontSize: 11, opacity: 0.65, fontFamily: "var(--font-mono)" }}>
                      {srv.transport === "http" ? srv.url : `${srv.command} ${srv.args.slice(0, 2).join(" ")}`}
                    </span>
                  </div>
                  <div style={{ display: "flex", gap: 5 }}>
                    {srv.tools.length > 0 && (
                      <button
                        type="button"
                        className="btn btn-ghost"
                        style={{ padding: "2px 7px", fontSize: 10 }}
                        onClick={() => setExpandedToolsId(expanded ? "" : srv.id)}
                      >
                        <Wrench size={10} />
                        {expanded ? "Hide Tools" : "Tools"}
                      </button>
                    )}
                    <button
                      type="button"
                      className={`btn ${isConn ? "btn-ghost" : "btn-cyan"}`}
                      style={{ padding: "2px 8px", fontSize: 10 }}
                      disabled={busyId === srv.id}
                      onClick={() => void handleToggle(srv)}
                    >
                      {busyId === srv.id ? "..." : isConn ? "Disconnect" : "Connect"}
                    </button>
                    <button
                      type="button"
                      className="btn btn-ghost"
                      style={{ padding: "2px 6px", fontSize: 10, color: "#fca5a5" }}
                      disabled={busyId === srv.id}
                      onClick={() => void handleDelete(srv)}
                      title="Delete MCP server"
                    >
                      <Trash2 size={11} />
                    </button>
                  </div>
                </div>
                {srv.error && (
                  <div style={{ fontSize: 11, color: "#fca5a5", marginTop: 4 }}>{srv.error}</div>
                )}
                {expanded && srv.tools.length > 0 && (
                  <div style={{ display: "flex", flexWrap: "wrap", gap: 4, marginTop: 6 }}>
                    {srv.tools.map((t) => (
                      <span
                        key={t.name}
                        className="pill-badge"
                        style={{ fontSize: 10, fontFamily: "var(--font-mono)" }}
                        title={t.description || t.name}
                      >
                        {t.mcpName}
                      </span>
                    ))}
                  </div>
                )}
              </div>
            );
          })}
        </div>
      )}
    </div>
  );
}
