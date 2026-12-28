import assert from "node:assert/strict";
import test from "node:test";

import { CalcError, EMPTY, display, evaluate, formatNumber, press, toggleSign } from "./calc.js";

// "12+3" -> ["1","2","+","3"]; functions and multi-char tokens are given as they are.
const toks = (...parts) => parts.flatMap((p) => (/^[0-9.]+$/.test(p) ? p.split("") : [p]));
const calc = (...parts) => formatNumber(evaluate(toks(...parts)));
const fails = (code, ...parts) =>
  assert.throws(() => evaluate(toks(...parts)), (e) => e instanceof CalcError && e.code === code);

test("приоритеты: × и ÷ раньше + и −, скобки, степень правоассоциативна", () => {
  assert.equal(calc("2", "+", "3", "×", "4"), "14");
  assert.equal(calc("(", "2", "+", "3", ")", "×", "4"), "20");
  assert.equal(calc("10", "−", "4", "−", "3"), "3");
  assert.equal(calc("8", "÷", "4", "÷", "2"), "1");
  assert.equal(calc("2", "^", "3", "^", "2"), "512");
  assert.equal(calc("2", "×", "3", "^", "2"), "18");
});

test("унарный минус: −2^2 = −4, степень с отрицательным показателем", () => {
  assert.equal(calc("−", "2", "^", "2"), "-4");
  assert.equal(calc("(", "−", "2", ")", "^", "2"), "4");
  assert.equal(calc("2", "^", "−", "1"), "0.5");
  assert.equal(calc("3", "×", "−", "2"), "-6");
});

test("неявное умножение: 2π, 3(1+1), (2)(3), 2√(9)", () => {
  assert.equal(calc("2", "π"), "6.28318530718");
  assert.equal(calc("3", "(", "1", "+", "1", ")"), "6");
  assert.equal(calc("(", "2", ")", "(", "3", ")"), "6");
  assert.equal(calc("2", "√(", "9", ")"), "6");
});

test("функции и константы", () => {
  assert.equal(calc("√(", "2", ")"), "1.41421356237");
  assert.equal(calc("ln(", "e", ")"), "1");
  assert.equal(calc("log₂(", "1024", ")"), "10");
  assert.equal(calc("lg(", "1000", ")"), "3");
  assert.equal(calc("exp(", "1", ")"), "2.71828182846");
  assert.equal(calc("log₂(", "4096", "÷", "4", ")"), "10");
});

test("ошибки: деление на 0, области определения, скобки, синтаксис, переполнение", () => {
  fails("divZero", "1", "÷", "0");
  fails("divZero", "1", "÷", "(", "2", "−", "2", ")");
  fails("divZero", "0", "^", "−", "1");
  fails("domain", "√(", "−", "1", ")");
  fails("domain", "ln(", "0", ")");
  fails("domain", "lg(", "−", "5", ")");
  fails("domain", "(", "−", "8", ")", "^", "0.5");
  fails("noClose", "(", "1", "+", "2");
  fails("noClose", "√(", "4");
  fails("extraClose", "1", "+", "2", ")");
  fails("syntax", "1", "+");
  fails("syntax", "×", "2");
  fails("syntax", "1.2.3");
  fails("syntax", ".");
  fails("syntax");
  fails("overflow", "10", "^", "20");
  fails("overflow", "exp(", "1000", ")");
});

test("вывод: 12 значащих цифр, без экспоненты и лишних нулей", () => {
  assert.equal(formatNumber(1 / 3), "0.333333333333");
  assert.equal(formatNumber(2 / 3), "0.666666666667");
  assert.equal(formatNumber(0.1 + 0.2), "0.3");
  assert.equal(formatNumber(1e-7), "0.0000001");
  assert.equal(formatNumber(-2.5), "-2.5");
  assert.equal(formatNumber(4096), "4096");
  assert.equal(formatNumber(-0), "0");
  assert.equal(formatNumber(1e-15), "0.000000000000001");
  assert.equal(formatNumber(1.5e-9), "0.0000000015");
});

test("погрешность double не попадает в ответ", () => {
  assert.equal(calc("exp(", "ln(", "4096", ")", ")"), "4096");     // 4095.999999999997
  assert.equal(calc("√(", "2", ")", "^", "2"), "2");               // 2.0000000000000004
  assert.equal(calc("0.1", "+", "0.2", "−", "0.3"), "0");          // 5.55e-17
  assert.equal(calc("lg(", "1000", ")"), "3");
  assert.equal(calc("log₂(", "2", "^", "40", ")"), "40");
});

test("целые до 10^15 - точно, все цифры (целый ответ проверяется без допуска)", () => {
  assert.equal(calc("2", "^", "40"), "1099511627776");
  assert.equal(calc("2", "^", "48", "−", "1"), "281474976710655");
  assert.equal(calc("123456789012"), "123456789012");
  assert.equal(calc("999999999999999"), "999999999999999");
  assert.equal(calc("4", "×", "1024", "×", "1024", "×", "1024"), "4294967296");
});

test("кнопки: =, продолжение от результата, новый ввод после результата, ⌫ и C", () => {
  let s = EMPTY;
  for (const key of ["1", "÷", "4"]) s = press(s, key);
  s = press(s, "=");
  assert.equal(s.result, "0.25");
  s = press(s, "×");
  s = press(s, "8");
  assert.equal(display(s.tokens), "0.25 × 8");
  assert.equal(display(["3", "×", "−", "2"]), "3 × −2");
  assert.equal(display(["−", "√(", "4", ")", "−", "1"]), "−√(4) − 1");
  s = press(s, "=");
  assert.equal(s.result, "2");
  s = press(s, "7");
  assert.deepEqual(s.tokens, ["7"]);
  s = press(s, "÷");
  s = press(s, "0");
  s = press(s, "=");
  assert.equal(s.error, "divZero");
  assert.equal(s.result, null);
  s = press(s, "⌫");
  assert.deepEqual(s.tokens, ["7", "÷"]);
  s = press(s, "C");
  assert.deepEqual(s, EMPTY);
});

test("отрицательный результат продолжается в скобках: (−3)^2 = 9, как на экране", () => {
  let s = EMPTY;
  for (const key of ["2", "−", "5", "="]) s = press(s, key);
  assert.equal(s.result, "-3");
  s = press(s, "^");
  assert.equal(display(s.tokens), "(−3)^");
  for (const key of ["2", "="]) s = press(s, key);
  assert.equal(s.result, "9");
});

test("результат - обычные цифры: дописанная цифра продолжает число, как на экране", () => {
  let s = EMPTY;
  for (const key of ["2", "="]) s = press(s, key);
  s = press(s, "×");
  s = press(s, "⌫");
  s = press(s, "5");
  assert.equal(display(s.tokens), "25");
  s = press(s, "=");
  assert.equal(s.result, "25");
});

// What the server accepts in a number answer (grading/quiz.py: parse_number, MAX_TEXT_ANSWER)
const SERVER_NUMBER = /^-?(\d+)(\.\d+)?$/;

test("случайные нажатия: только ошибки калькулятора, результат всегда принимается сервером", () => {
  const keys = ["0", "1", "2", "5", "9", ".", "+", "−", "×", "÷", "^", "(", ")", "√(", "ln(", "log₂(", "lg(", "exp(",
                "π", "e", "⌫", "C", "="];
  let seed = 12345;
  const rnd = () => ((seed = (seed * 1103515245 + 12345) % 2147483648) / 2147483648);
  let results = 0;
  for (let run = 0; run < 20000; run++) {
    let s = EMPTY;
    const length = 1 + Math.floor(rnd() * 14);
    for (let i = 0; i < length; i++) s = press(s, keys[Math.floor(rnd() * keys.length)]);
    s = press(s, "=");
    if (s.result !== null) {
      results++;
      assert.match(s.result, SERVER_NUMBER, display(s.tokens));
      assert.ok(s.result.length <= 100, display(s.tokens));
      assert.ok(Math.abs(Number(s.result)) < 1e15);
    } else {
      assert.ok(["divZero", "noClose", "extraClose", "domain", "overflow", "syntax"].includes(s.error), String(s.error));
    }
  }
  assert.ok(results > 1000);
});

test("кнопка ±: добавляет минус, убирает любой знак в начале", () => {
  assert.equal(toggleSign("12,5"), "-12,5");
  assert.equal(toggleSign("-12,5"), "12,5");
  assert.equal(toggleSign("−3"), "3");
  assert.equal(toggleSign("– 3"), "3");
  assert.equal(toggleSign("+3"), "-3");
  assert.equal(toggleSign(""), "-");
  assert.equal(toggleSign("-"), "");
  assert.equal(toggleSign(toggleSign("0.5")), "0.5");
});
