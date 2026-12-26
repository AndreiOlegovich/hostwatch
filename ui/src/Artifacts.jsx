import { useState } from "react";
import { CopyButton } from "./CopyButton.jsx";
import { plural, shortDateFormat, timeFormat } from "./lib.js";

const KINDS = [
  { id: "worktree", label: "Worktrees" },
  { id: "branch", label: "Branches" },
  { id: "container", label: "Containers" },
];
const ORIGINS = [
  { id: "created", title: "Created in this session" },
  { id: "inherited", title: "Inherited" },
  { id: "recreated", title: "Recreated: it existed before the session" },
  { id: "other", title: "Created at the same time, probably by another session" },
];

function short(path, home) {
  return home && path.startsWith(`${home}/`) ? `~${path.slice(home.length)}` : path;
}

function when(iso) {
  if (!iso) return "";
  const date = new Date(iso);
  return `${shortDateFormat.format(date)} ${timeFormat.format(date)}`;
}

// [text, tag colour] pairs; "gone" is the warning colour, "agent" the good one.
function statuses({ kind, state }) {
  if (state.exists === null) return [["status unknown", ""]];
  if (kind === "container") {
    if (!state.exists) return [["deleted", ""]];
    return [state.running ? ["running", "gone"] : ["stopped", ""]];
  }
  const tags = [state.exists ? ["exists", "gone"] : ["deleted", ""]];
  if (state.in_main === true) tags.push(["in main", "agent"]);
  else if (state.in_main === false) tags.push(["not in main", "gone"]);
  else tags.push(["main: unknown", ""]);
  if (state.dirty) tags.push(["uncommitted changes", "gone"]);
  return tags;
}

function Item({ item, home }) {
  const losesWork = item.kind === "branch" && item.state.in_main !== true;
  return (
    <li>
      <span className="subject">
        <code>{short(item.name, home)}</code>
      </span>
      <span className="tags">
        {statuses(item).map(([text, tone]) => (
          <span key={text} className={`tag ${tone}`}>
            {text}
          </span>
        ))}
      </span>
      <span className="commit-meta" style={{ gridColumn: "1 / -1" }}>
        {[when(item.time), item.kind !== "container" && short(item.repo, home)].filter(Boolean).join(" · ")}
        {item.from_session && (
          <>
            {" · "}
            <a href={`#/${item.from_session.source}/${item.from_session.id}`}>created in another session</a>
          </>
        )}
        {item.line && ` · “${item.line}”`}
      </span>
      {(item.commands.stop || item.commands.delete) && (
        <span className="artifact-actions">
          {item.commands.stop && <CopyButton text={item.commands.stop} label="Copy stop" className="btn small" />}
          {item.commands.delete && (
            <CopyButton
              text={item.commands.delete}
              label={losesWork ? "Copy delete (loses commits)" : "Copy delete"}
              className="btn small"
            />
          )}
        </span>
      )}
    </li>
  );
}

function Throwaway({ runs }) {
  const [open, setOpen] = useState(false);
  return (
    <>
      <p>
        {plural(runs.length, "throwaway container")} (<code>--rm</code>){" "}
        <button type="button" className="link" aria-expanded={open} onClick={() => setOpen(!open)}>
          {open ? "Hide list" : "Show list"}
        </button>
      </p>
      {open && (
        <ul className="files">
          {runs.map((run, index) => (
            <li key={index} title={run.name}>
              {when(run.time)} {run.name}
            </li>
          ))}
        </ul>
      )}
    </>
  );
}

export function Artifacts({ found, sectionRef, home }) {
  if (!found.items.length && !found.throwaway.length) return null;
  return (
    <section className="artifacts" ref={sectionRef}>
      <h2>Branches & containers</h2>
      {!found.checked && <p className="muted">The host helper is not running, so nothing could be checked.</p>}
      {found.checked && !found.docker && <p className="muted">Docker did not answer: containers are not checked.</p>}
      {ORIGINS.map((origin) => {
        const items = found.items.filter((item) => item.origin === origin.id);
        if (!items.length) return null;
        return (
          <div key={origin.id}>
            <h3>{origin.title}</h3>
            {KINDS.map((kind) => {
              const rows = items.filter((item) => item.kind === kind.id);
              if (!rows.length) return null;
              return (
                <div key={kind.id}>
                  <p className="muted small">{kind.label}</p>
                  <ul className="commits">
                    {rows.map((item) => (
                      <Item key={`${item.repo}/${item.name}`} item={item} home={home} />
                    ))}
                  </ul>
                </div>
              );
            })}
          </div>
        );
      })}
      {found.throwaway.length > 0 && <Throwaway runs={found.throwaway} />}
    </section>
  );
}
