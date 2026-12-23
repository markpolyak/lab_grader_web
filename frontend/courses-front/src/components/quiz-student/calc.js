// Калькулятор на странице квиза (docs/QUIZ_QUESTION_TYPES_PLAN.md §10.2).
// Выражение - список токенов с экранных кнопок; разбор - рекурсивный спуск,
// без eval/Function. Точность - double, вывод до 10 значащих цифр обычной
// десятичной записью (сервер не принимает «1e3» в ответе).

export const SIGNIFICANT = 10;
// Larger results are refused: they do not fit a plain decimal answer field.
export const LIMIT = 1e15;

// Function tokens carry their opening bracket.
export const FUNCTIONS = {
  "√(": Math.sqrt,
  "ln(": Math.log,
  "log₂(": Math.log2,
  "lg(": Math.log10,
  "exp(": Math.exp,
};
const DOMAIN = {
  "√(": (x) => x >= 0,
  "ln(": (x) => x > 0,
  "log₂(": (x) => x > 0,
  "lg(": (x) => x > 0,
  "exp(": () => true,
};
const CONSTANTS = { π: Math.PI, e: Math.E };
const BINARY = new Set(["+", "−", "×", "÷", "^"]);

export class CalcError extends Error {
  constructor(code) {
    super(code);
    this.code = code; // divZero | noClose | extraClose | domain | overflow | syntax
  }
}

const isDigit = (tok) => (tok.length === 1 && tok >= "0" && tok <= "9") || tok === ".";
// A result reused in the next expression: "#<number>"
const isResult = (tok) => tok.startsWith("#");

// Starts an operand - when it follows a complete one, a × is implied: 2π, 3(1+1), (2)(3).
const startsOperand = (tok) =>
  tok !== undefined && (isDigit(tok) || isResult(tok) || tok in CONSTANTS || tok in FUNCTIONS || tok === "(");

export function evaluate(tokens) {
  let pos = 0;
  const peek = () => tokens[pos];

  const number = () => {
    if (isResult(peek())) return Number(tokens[pos++].slice(1));
    let text = "";
    while (peek() !== undefined && isDigit(peek())) text += tokens[pos++];
    if (text === "." || (text.match(/\./g) || []).length > 1) throw new CalcError("syntax");
    return Number(text);
  };

  const primary = () => {
    const tok = peek();
    if (tok === undefined) throw new CalcError("syntax");
    if (isDigit(tok) || isResult(tok)) return number();
    if (tok in CONSTANTS) {
      pos++;
      return CONSTANTS[tok];
    }
    if (tok in FUNCTIONS || tok === "(") {
      pos++;
      const inner = expression();
      if (peek() === undefined) throw new CalcError("noClose");
      if (peek() !== ")") throw new CalcError("syntax");
      pos++;
      if (tok === "(") return inner;
      if (!DOMAIN[tok](inner)) throw new CalcError("domain");
      return FUNCTIONS[tok](inner);
    }
    throw new CalcError("syntax");
  };

  // Right-associative: 2^3^2 = 2^9; the exponent may carry a sign: 2^−1.
  const power = () => {
    const base = primary();
    if (peek() !== "^") return base;
    pos++;
    const exponent = unary();
    if (base === 0 && exponent < 0) throw new CalcError("divZero");
    const result = Math.pow(base, exponent);
    if (Number.isNaN(result)) throw new CalcError("domain");
    return result;
  };

  // −2^2 = −4, as on paper.
  const unary = () => {
    if (peek() === "−") {
      pos++;
      return -unary();
    }
    if (peek() === "+") {
      pos++;
      return unary();
    }
    return power();
  };

  const term = () => {
    let value = unary();
    for (;;) {
      const tok = peek();
      if (tok === "×" || tok === "÷") {
        pos++;
        const right = unary();
        if (tok === "÷" && right === 0) throw new CalcError("divZero");
        value = tok === "×" ? value * right : value / right;
      } else if (startsOperand(tok)) {
        value *= unary();
      } else {
        return value;
      }
    }
  };

  const expression = () => {
    let value = term();
    while (peek() === "+" || peek() === "−") {
      const tok = tokens[pos++];
      const right = term();
      value = tok === "+" ? value + right : value - right;
    }
    return value;
  };

  if (tokens.length === 0) throw new CalcError("syntax");
  const value = expression();
  if (pos < tokens.length) throw new CalcError(tokens[pos] === ")" ? "extraClose" : "syntax");
  if (!Number.isFinite(value) || Math.abs(value) >= LIMIT) throw new CalcError("overflow");
  return value;
}

/** Plain decimal, up to SIGNIFICANT significant digits, no exponent, no trailing zeros. */
export function formatNumber(value) {
  if (value === 0 || Object.is(value, -0)) return "0";
  const [mantissa, exp] = value.toExponential(SIGNIFICANT - 1).split("e");
  const negative = mantissa.startsWith("-");
  const digits = mantissa.replace("-", "").replace(".", "");
  const point = Number(exp) + 1; // digits before the decimal point
  let text;
  if (point <= 0) text = "0." + "0".repeat(-point) + digits;
  else if (point >= digits.length) text = digits + "0".repeat(point - digits.length);
  else text = digits.slice(0, point) + "." + digits.slice(point);
  if (text.includes(".")) text = text.replace(/0+$/, "").replace(/\.$/, "");
  if (/^0(\.0*)?$/.test(text)) return "0";
  return (negative ? "-" : "") + text;
}

/** Calculator state after one button; `result` is the last "=" or null. */
export function press(state, key) {
  const { tokens, result } = state;
  if (key === "C") return { tokens: [], result: null, error: null };
  if (key === "⌫") return { tokens: tokens.slice(0, -1), result: null, error: null };
  if (key === "=") {
    try {
      const value = evaluate(tokens);
      const text = formatNumber(value);
      return { tokens, result: text, error: null, done: true };
    } catch (e) {
      if (e instanceof CalcError) return { tokens, result: null, error: e.code };
      throw e;
    }
  }
  // After "=": an operator continues from the result, anything else starts anew.
  if (state.done) {
    const start = BINARY.has(key) && result !== null ? ["#" + result] : [];
    return { tokens: [...start, key], result: null, error: null };
  }
  return { tokens: [...tokens, key], result: null, error: null };
}

export const EMPTY = { tokens: [], result: null, error: null };

/** What the expression line shows. */
export function display(tokens) {
  return tokens
    .map((tok) => {
      if (isResult(tok)) return tok.slice(1).replace("-", "−");
      if (tok === "exp(") return "e^(";
      if (BINARY.has(tok) && tok !== "^") return ` ${tok} `;
      return tok;
    })
    .join("")
    .replace(/\s+/g, " ")
    .trim();
}
