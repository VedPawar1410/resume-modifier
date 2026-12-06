import type { RoleMode } from "../types";

const OPTIONS: { value: RoleMode; label: string; hint: string }[] = [
  { value: "default", label: "Standard", hint: "Your usual résumé" },
  { value: "ba", label: "Business analyst", hint: "Same facts, framed for analyst roles: users, requirements, process, outcomes" },
];

// "Résumé style" picker shown beside each Generate button. Standard is always the default.
export function RoleModeToggle({ value, onChange, disabled }: { value: RoleMode; onChange: (m: RoleMode) => void; disabled?: boolean }) {
  return (
    <div className="role-mode">
      <span className="eyebrow role-mode__label" id="role-mode-label">Résumé style</span>
      <div className="segmented" role="radiogroup" aria-labelledby="role-mode-label">
        {OPTIONS.map((o) => (
          <button
            key={o.value}
            type="button"
            role="radio"
            aria-checked={value === o.value}
            className={value === o.value ? "is-on" : ""}
            title={o.hint}
            disabled={disabled}
            onClick={() => onChange(o.value)}
          >
            {o.label}
          </button>
        ))}
      </div>
    </div>
  );
}
