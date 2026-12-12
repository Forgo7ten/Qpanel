import { useEffect, useRef, useState } from "react";
import { Minus, Plus } from "lucide-react";

function getStepDecimals(step: number): number {
  const s = String(step);
  const dot = s.indexOf(".");
  return dot === -1 ? 0 : s.length - dot - 1;
}

function clampAndRound(raw: number, min: number, max: number, decimals: number): number {
  const clamped = Math.min(max, Math.max(min, raw));
  return decimals > 0 ? Number(clamped.toFixed(decimals)) : Math.round(clamped);
}

export function NumberStepper({
  value,
  onChange,
  min = 1,
  max = 1000,
  step = 1,
  precision,
  disabled = false,
  className = "",
}: {
  value: number;
  onChange: (next: number) => void;
  min?: number;
  max?: number;
  step?: number;
  precision?: number;
  disabled?: boolean;
  className?: string;
}) {
  const decimals = precision !== undefined ? precision : getStepDecimals(step);
  const formatVal = (v: number) =>
    decimals > 0 ? Number(v.toFixed(decimals)).toString() : String(Math.round(v));
  const [draft, setDraft] = useState<string>(() => formatVal(value));
  const focusedRef = useRef(false);

  useEffect(() => {
    if (focusedRef.current) {
      const curNum = Number(draft);
      if (draft !== "" && draft !== "-" && Number.isFinite(curNum) && Math.abs(curNum - value) <= 1e-9) {
        return;
      }
    }
    setDraft(formatVal(value));
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [value, decimals]);

  const emitIfChanged = (next: number) => {
    if (Math.abs(next - value) > 1e-9) {
      onChange(next);
    }
  };

  const commitText = (text: string) => {
    const trimmed = text.trim();
    const parsed = Number(trimmed);
    if (!trimmed || Number.isNaN(parsed)) {
      setDraft(formatVal(value));
      return;
    }
    const next = clampAndRound(parsed, min, max, decimals);
    emitIfChanged(next);
    setDraft(formatVal(next));
  };

  const stepBy = (delta: number) => {
    if (disabled) return;
    const base = Number.isFinite(Number(draft)) && draft.trim() !== "" ? Number(draft) : value;
    const stepDec = Math.max(decimals, getStepDecimals(step));
    const next = clampAndRound(base + delta * step, min, max, stepDec);
    emitIfChanged(next);
    setDraft(formatVal(next));
  };

  return (
    <div
      className={`inline-flex h-8 items-center overflow-hidden rounded-lg border border-[var(--qp-border)] bg-[var(--qp-surface)] transition focus-within:border-blue-500 ${
        disabled ? "opacity-50" : ""
      } ${className}`}
    >
      <button
        type="button"
        tabIndex={-1}
        disabled={disabled || value <= min}
        onClick={() => stepBy(-1)}
        title="减小"
        className="flex h-full w-7 shrink-0 items-center justify-center border-r border-[var(--qp-border)] text-[var(--qp-muted)] transition hover:bg-[var(--qp-surface-2)] hover:text-[var(--qp-text)] active:bg-blue-500/15 disabled:pointer-events-none disabled:opacity-30"
      >
        <Minus className="h-3 w-3" />
      </button>
      <input
        type="text"
        inputMode={decimals > 0 ? "decimal" : "numeric"}
        disabled={disabled}
        value={draft}
        onFocus={() => {
          focusedRef.current = true;
        }}
        onChange={(e) => {
          const nextText = e.target.value;
          const pattern = decimals > 0 ? /^-?\d*\.?\d*$/ : /^-?\d*$/;
          if (pattern.test(nextText)) {
            setDraft(nextText);
            if (nextText !== "" && nextText !== "-" && !nextText.endsWith(".")) {
              const num = Number(nextText);
              if (Number.isFinite(num) && num >= min && num <= max) {
                emitIfChanged(clampAndRound(num, min, max, decimals));
              }
            }
          }
        }}
        onBlur={() => {
          focusedRef.current = false;
          commitText(draft);
        }}
        onKeyDown={(e) => {
          if (e.key === "ArrowUp") {
            e.preventDefault();
            stepBy(1);
          } else if (e.key === "ArrowDown") {
            e.preventDefault();
            stepBy(-1);
          } else if (e.key === "Enter") {
            commitText(draft);
          }
        }}
        className="tabular-nums h-full min-w-0 flex-1 bg-transparent px-2 text-center font-mono text-xs text-[var(--qp-text)] outline-none"
      />
      <button
        type="button"
        tabIndex={-1}
        disabled={disabled || value >= max}
        onClick={() => stepBy(1)}
        title="增大"
        className="flex h-full w-7 shrink-0 items-center justify-center border-l border-[var(--qp-border)] text-[var(--qp-muted)] transition hover:bg-[var(--qp-surface-2)] hover:text-[var(--qp-text)] active:bg-blue-500/15 disabled:pointer-events-none disabled:opacity-30"
      >
        <Plus className="h-3 w-3" />
      </button>
    </div>
  );
}
