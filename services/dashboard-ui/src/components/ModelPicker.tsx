import { useEffect, useMemo, useRef, useState } from "react";

/** A model id field with a list to pick from. Opening it always shows the whole list, even
 *  when the field already holds a model; typing narrows it. Any id can still be typed, so a
 *  model missing from the list (or a list that failed to load) does not block the form. */
export function ModelPicker({
  value,
  onChange,
  models,
  placeholder,
}: {
  value: string;
  onChange: (model: string) => void;
  models: string[];
  placeholder?: string;
}) {
  const [open, setOpen] = useState(false);
  // What the person has typed since opening the list; null until they type.
  const [typed, setTyped] = useState<string | null>(null);
  const [active, setActive] = useState(-1);
  const listRef = useRef<HTMLUListElement>(null);

  const shown = useMemo(() => {
    const words = (typed ?? "").toLowerCase().split(/\s+/).filter(Boolean);
    if (!words.length) return models;
    return models.filter((m) => words.every((w) => m.toLowerCase().includes(w)));
  }, [models, typed]);

  // Keep the highlighted row in view (on opening, that is the model already chosen).
  useEffect(() => {
    if (!open || active < 0) return;
    listRef.current?.children[active]?.scrollIntoView({ block: "nearest" });
  }, [open, active]);

  function openList() {
    setTyped(null);
    setActive(models.indexOf(value));
    setOpen(true);
  }

  function pick(model: string) {
    onChange(model);
    setOpen(false);
  }

  function onKeyDown(e: React.KeyboardEvent<HTMLInputElement>) {
    if (e.key === "Escape") {
      setOpen(false);
    } else if (e.key === "ArrowDown" || e.key === "ArrowUp") {
      e.preventDefault();
      if (!open) return openList();
      if (!shown.length) return;
      const step = e.key === "ArrowDown" ? 1 : -1;
      setActive((a) => (a + step + shown.length) % shown.length);
    } else if (e.key === "Enter" && open && active >= 0 && shown[active]) {
      e.preventDefault();
      pick(shown[active]);
    }
  }

  return (
    <div className="picker">
      <input
        role="combobox"
        aria-expanded={open}
        aria-autocomplete="list"
        autoComplete="off"
        spellCheck={false}
        placeholder={placeholder}
        value={value}
        onFocus={(e) => {
          e.target.select(); // typing replaces the current model instead of adding to it
          openList();
        }}
        onClick={() => {
          if (!open) openList();
        }}
        onBlur={() => setOpen(false)}
        onChange={(e) => {
          onChange(e.target.value);
          setTyped(e.target.value);
          setActive(0);
          setOpen(document.activeElement === e.target);
        }}
        onKeyDown={onKeyDown}
      />
      {open && models.length ? (
        <ul className="picker-list" role="listbox" ref={listRef}>
          {shown.map((m, i) => (
            <li
              key={m}
              role="option"
              aria-selected={m === value}
              className={`picker-option${i === active ? " active" : ""}${m === value ? " chosen" : ""}`}
              // mousedown, not click: the field must keep focus so the list is still there.
              onMouseDown={(e) => {
                e.preventDefault();
                pick(m);
              }}
              onMouseEnter={() => setActive(i)}
            >
              {m}
            </li>
          ))}
          {!shown.length ? <li className="picker-note">No model in the list matches. You can still use this id.</li> : null}
        </ul>
      ) : null}
    </div>
  );
}
