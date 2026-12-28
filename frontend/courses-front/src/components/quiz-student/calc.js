// Калькулятор на странице квиза (docs/QUIZ_QUESTION_TYPES_PLAN.md §10.2).
// Выражение - список токенов с экранных кнопок; разбор - рекурсивный спуск,
// без eval/Function. Точность - double; вывод обычной десятичной записью
// (сервер не принимает «1e3» в ответе).

// Significant digits shown: enough to hide float noise (exp(ln(4096)) =
// 4095.999999999997 -> 4096). Integers from 1e12 are shown in full - below
// LIMIT a double holds them exactly, and an integer answer must match exactly
// (2^40 = 1099511627776).
export const SIGNIFICANT = 12;
// Larger results are refused: they do not fit a plain decimal answer field.
export const LIMIT = 1e15;
// Smaller ones are float noise (0.1 + 0.2 − 0.3) - shown as 0.
export const TINY = 1e-15;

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

// Starts an operand - when it follows a complete one, a × is implied: 2π, 3(1+1), (2)(3).
const startsOperand = (tok) =>
  tok !== undefined && (isDigit(tok) || tok in CONSTANTS || tok in FUNCTIONS || tok === "(");

export function evaluate(tokens) {
  let pos = 0;
  const peek = () => tokens[pos];

  const number = () => {
    let text = "";
    while (peek() !== undefined && isDigit(peek())) text += tokens[pos++];
    if (text === "." || (text.match(/\./g) || []).length > 1) throw new CalcError("syntax");
    return Number(text);
  };

  const primary = () => {
    const tok = peek();
    if (tok === undefined) throw new CalcError("syntax");
    if (isDigit(tok)) return number();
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

/** Plain decimal, SIGNIFICANT significant digits (integers from 1e12 in full), no exponent or trailing zeros. */
export function formatNumber(value) {
  if (Math.abs(value) < TINY) return "0";
  const digits = Math.abs(value) >= 10 ** SIGNIFICANT ? Math.floor(Math.log10(Math.abs(value))) + 1 : SIGNIFICANT;
  const [mantissa, exp] = value.toExponential(Math.min(digits, 15) - 1).split("e");
  const negative = mantissa.startsWith("-");
  const shown = mantissa.replace("-", "").replace(".", "");
  const point = Number(exp) + 1; // digits before the decimal point
  let text;
  if (point <= 0) text = "0." + "0".repeat(-point) + shown;
  else if (point >= shown.length) text = shown + "0".repeat(point - shown.length);
  else text = shown.slice(0, point) + "." + shown.slice(point);
  if (text.includes(".")) text = text.replace(/0+$/, "").replace(/\.$/, "");
  if (/^0(\.0*)?$/.test(text)) return "0";
  return (negative ? "-" : "") + text;
}

/** A result as tokens to go on with: digits, a negative one in brackets - (−3)^2 = 9, as shown. */
const resultTokens = (text) =>
  text.startsWith("-") ? ["(", "−", ...text.slice(1).split(""), ")"] : text.split("");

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
    const start = BINARY.has(key) && result !== null ? resultTokens(result) : [];
    return { tokens: [...start, key], result: null, error: null };
  }
  return { tokens: [...tokens, key], result: null, error: null };
}

export const EMPTY = { tokens: [], result: null, error: null };

/** What the expression line shows. */
export function display(tokens) {
  return tokens
    .map((tok, i) => {
      if (tok === "exp(") return "e^(";
      // A sign (start, after a bracket or an operator) sticks to its number: (−3), 3 × −2
      const prev = tokens[i - 1];
      const sign = (tok === "−" || tok === "+") && (prev === undefined || prev === "(" || prev in FUNCTIONS || BINARY.has(prev));
      if (BINARY.has(tok) && tok !== "^" && !sign) return ` ${tok} `;
      return tok;
    })
    .join("")
    .replace(/\s+/g, " ")
    .trim();
}

/**
 * The "±" button by a number field: the iPhone number keypad has no minus.
 * Removes a leading sign (any dash a keyboard may type) or adds a minus.
 */
export function toggleSign(text) {
  const value = text.trimStart();
  if (/^[-−–—]/.test(value)) return value.slice(1).trimStart();
  if (value.startsWith("+")) return "-" + value.slice(1).trimStart();
  return "-" + value;
}
