import { useEffect, useRef, useState } from "react";
import { api, errorText } from "./api";
import { DiffLines } from "./DiffLines";
import type { DiffSection, VersionDetail, VersionSummary } from "./types";
import { Markdown, timeText } from "./ui";

type Selection = { number: number; previous?: number };

/** A read-only viewer: opening a snapshot never replaces the live editor. */
export function VersionHistory({
  projectId,
  versions,
  published,
  canExportDraft,
  onExport,
  onClose,
}: {
  projectId: string;
  versions: VersionSummary[];
  published: number | null;
  canExportDraft: boolean;
  onExport: (number?: number, legacy?: boolean) => Promise<void>;
  onClose: () => void;
}) {
  const ref = useRef<HTMLDialogElement>(null);
  const [selection, select] = useState<Selection | null>(null);
  useEffect(() => {
    const dialog = ref.current!;
    const opener = document.activeElement;
    dialog.showModal();
    return () => {
      dialog.close();
      if (opener instanceof HTMLElement && opener.isConnected) opener.focus();
    };
  }, []);
  return (
    <dialog
      ref={ref}
      className="version-history"
      aria-label="版本记录"
      onCancel={onClose}
    >
      <header className="history-head">
        <h2>版本记录</h2>
        <button type="button" className="btn btn--text" onClick={onClose}>
          关闭
        </button>
      </header>
      <p className="quiet">
        这里是只读记录。查看或下载旧稿，不会改变正在编辑的内容。
      </p>
      <div className="history-draft">
        <button
          type="button"
          disabled={!canExportDraft}
          className="btn btn--text"
          onClick={() => void onExport()}
        >
          下载当前草稿
        </button>
      </div>
      {versions.length === 0 && (
        <p className="quiet">还没有版本记录。审查时会自动留存当前稿。</p>
      )}
      <ol className="history-list">
        {versions.map((version, i) => {
          const previous = versions[i + 1];
          const selected = selection?.number === version.number;
          return (
            <li key={version.id}>
              <div className="history-row">
                <button
                  type="button"
                  className="history-pick"
                  aria-expanded={selected}
                  onClick={() =>
                    select(
                      selected && !selection.previous
                        ? null
                        : { number: version.number },
                    )
                  }
                >
                  <strong>
                    v{version.number}
                    {version.number === published ? " · 当前交付稿" : ""}
                  </strong>
                  <span>
                    {version.note} · {timeText(version.created_at)}
                  </span>
                </button>
                {previous && (
                  <button
                    type="button"
                    className="btn btn--text"
                    onClick={() =>
                      select({
                        number: version.number,
                        previous: previous.number,
                      })
                    }
                  >
                    对比 v{previous.number}
                  </button>
                )}
              </div>
              {selected && (
                <HistoryPreview
                  key={`${projectId}:${selection.number}:${selection.previous ?? "preview"}`}
                  projectId={projectId}
                  selection={selection}
                  onExport={onExport}
                />
              )}
            </li>
          );
        })}
      </ol>
    </dialog>
  );
}

function HistoryPreview({
  projectId,
  selection: { number, previous },
  onExport,
}: {
  projectId: string;
  selection: Selection;
  onExport: (number: number, legacy: boolean) => Promise<void>;
}) {
  const [snapshot, setSnapshot] = useState<VersionDetail | null>(null);
  const [rows, setRows] = useState<DiffSection[] | null>(null);
  const [error, setError] = useState("");
  useEffect(() => {
    let active = true;
    const load =
      previous === undefined
        ? api.version(projectId, number).then((v) => {
            if (active) setSnapshot(v);
          })
        : api.diff(projectId, previous, number).then((diff) => {
            if (active) setRows(diff.sections);
          });
    void load.catch((e) => {
      if (active) setError(errorText(e));
    });
    return () => {
      active = false;
    };
  }, [projectId, number, previous]);
  if (error) return <p role="alert">{error}</p>;
  if (rows)
    return (
      <div
        className="history-preview"
        aria-label={`v${previous} 与 v${number} 的差异`}
      >
        {rows.length === 0 && <p>这两个版本的章节没有差异。</p>}
        {rows.map((row) => (
          <section key={row.code}>
            <h3>
              {row.num} {row.title}
            </h3>
            <DiffLines lines={row.lines} />
          </section>
        ))}
      </div>
    );
  if (!snapshot) return <p role="status">正在读取记录…</p>;
  const legacy = snapshot.frozen_markdown === null;
  return (
    <section className="history-preview" aria-label={`v${number} 只读预览`}>
      <button
        type="button"
        className="btn btn--text"
        onClick={() => void onExport(number, legacy)}
      >
        下载 v{number}
      </button>
      {legacy ? (
        <>
          <p className="quiet">旧版未留存导出原文，以下按历史章节展示。</p>
          {snapshot.sections.map((s) => (
            <section key={s.code}>
              <h3>
                {s.num} {s.title}
              </h3>
              <Markdown body={s.body} />
            </section>
          ))}
        </>
      ) : (
        <Markdown body={snapshot.frozen_markdown!} />
      )}
    </section>
  );
}
