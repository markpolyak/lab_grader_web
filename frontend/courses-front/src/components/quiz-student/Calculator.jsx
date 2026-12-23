import { useState } from "react";
import { useTranslation } from "react-i18next";
import { EMPTY, display, press } from "./calc";
import { CalcDisplay, CalcGrid, CalcKey, CalcPanel, CalcToggle } from "./styled";

// Калькулятор под полем ответа на числовой вопрос (§10.2 плана типов вопросов):
// только экранные кнопки, системная клавиатура не открывается.

// [key, label, extra props]; "=" spans two rows, "0" two columns.
const KEYS = [
  ["ln(", "ln"], ["log₂(", "log₂"], ["lg(", "lg"], ["exp(", "eˣ"], ["√(", "√"],
  ["(", "("], [")", ")"], ["^", "xʸ"], ["π", "π"], ["e", "e"],
  ["7"], ["8"], ["9"], ["÷"], ["⌫", "⌫", { $muted: true }],
  ["4"], ["5"], ["6"], ["×"], ["C", "C", { $muted: true }],
  ["1"], ["2"], ["3"], ["−"], ["=", "=", { $accent: true, style: { gridRow: "span 2" } }],
  ["0", "0", { style: { gridColumn: "span 2" } }], ["."], ["+"],
];

// eslint-disable-next-line react/prop-types
export const Calculator = ({ onResult, disabled }) => {
  const { t } = useTranslation();
  const [shown, setShown] = useState(false);
  const [state, setState] = useState(EMPTY);

  if (!shown) {
    return (
      <CalcToggle type="button" disabled={disabled} onClick={() => setShown(true)}>
        {t("quiz.calc.open")}
      </CalcToggle>
    );
  }
  const line = display(state.tokens);
  return (
    <CalcPanel>
      <CalcDisplay aria-live="polite">
        <div>{line || "0"}</div>
        <div style={{ fontWeight: 700, color: state.error ? "#c62828" : "#222", minHeight: "1.3em" }}>
          {state.error ? t(`quiz.calc.errors.${state.error}`) : state.result !== null ? `= ${state.result}` : ""}
        </div>
      </CalcDisplay>
      <CalcGrid>
        {KEYS.map(([key, label = key, props = {}]) => (
          <CalcKey key={key} type="button" disabled={disabled} onClick={() => setState((s) => press(s, key))} {...props}>
            {label}
          </CalcKey>
        ))}
      </CalcGrid>
      <div style={{ display: "flex", gap: 8 }}>
        <CalcToggle type="button" onClick={() => setShown(false)} style={{ flex: 1 }}>
          {t("quiz.calc.hide")}
        </CalcToggle>
        <CalcKey
          type="button"
          $accent
          style={{ flex: 2 }}
          disabled={disabled || state.result === null}
          onClick={() => onResult(state.result)}
        >
          {t("quiz.calc.toAnswer")}
        </CalcKey>
      </div>
    </CalcPanel>
  );
};

