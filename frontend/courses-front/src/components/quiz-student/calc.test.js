import assert from "node:assert/strict";
import test from "node:test";

import { CalcError, EMPTY, display, evaluate, formatNumber, press } from "./calc.js";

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
  assert.equal(calc("2", "π"), "6.283185307");
  assert.equal(calc("3", "(", "1", "+", "1", ")"), "6");
  assert.equal(calc("(", "2", ")", "(", "3", ")"), "6");
  assert.equal(calc("2", "√(", "9", ")"), "6");
});

test("функции и константы", () => {
  assert.equal(calc("√(", "2", ")"), "1.414213562");
  assert.equal(calc("ln(", "e", ")"), "1");
  assert.equal(calc("log₂(", "1024", ")"), "10");
  assert.equal(calc("lg(", "1000", ")"), "3");
  assert.equal(calc("exp(", "1", ")"), "2.718281828");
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

test("вывод: до 10 значащих цифр, без экспоненты и лишних нулей", () => {
  assert.equal(formatNumber(1 / 3), "0.3333333333");
  assert.equal(formatNumber(2 / 3), "0.6666666667");
  assert.equal(formatNumber(0.1 + 0.2), "0.3");
  assert.equal(formatNumber(1e-7), "0.0000001");
  assert.equal(formatNumber(123456789012), "123456789000");
  assert.equal(formatNumber(-2.5), "-2.5");
  assert.equal(formatNumber(4096), "4096");
  assert.equal(formatNumber(-0), "0");
  assert.equal(formatNumber(1e-15), "0.000000000000001");
});

test("кнопки: =, продолжение от результата, новый ввод после результата, ⌫ и C", () => {
  let s = EMPTY;
  for (const key of ["1", "÷", "4"]) s = press(s, key);
  s = press(s, "=");
  assert.equal(s.result, "0.25");
  s = press(s, "×");
  s = press(s, "8");
  assert.equal(display(s.tokens), "0.25 × 8");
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

test("отрицательный результат продолжается как число", () => {
  let s = EMPTY;
  for (const key of ["2", "−", "5", "="]) s = press(s, key);
  assert.equal(s.result, "-3");
  for (const key of ["^", "2", "="]) s = press(s, key);
  assert.equal(s.result, "9");
});
