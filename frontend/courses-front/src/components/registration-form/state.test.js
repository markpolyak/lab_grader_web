import test from "node:test";
import assert from "node:assert/strict";
import { formMode, registrationBody } from "./state.js";

test("formMode: режим формы по ответу /me", () => {
  assert.equal(formMode(undefined), "loading");
  assert.equal(formMode({ login: null }), "anonymous");
  assert.equal(formMode(null), "anonymous");
  assert.equal(formMode({ login: "alice", registered: true, name: "Алексеева Анна" }), "oneClick");
  assert.equal(formMode({ login: "dave", registered: false, group: "4432" }), "otherGroup");
  assert.equal(formMode({ login: "alice", registered: false, error: "STUDENT_AMBIGUOUS" }), "ambiguous");
  assert.equal(formMode({ login: "zhora", registered: false }), "nameOnly");
  // Таблица не ответила: форма с ФИО, регистрация сама скажет, что не так.
  assert.equal(formMode({ login: "zhora", registered: null, error: "SHEETS_UNAVAILABLE" }), "nameOnly");
});

test("registrationBody: вошедший студент логин не отправляет", () => {
  const form = { surname: "Жуков", name: "Жора", patronymic: "", github: "x" };
  assert.deepEqual(registrationBody(form, "nameOnly"), { surname: "Жуков", name: "Жора", patronymic: "" });
  assert.deepEqual(registrationBody(form, "anonymous"), form);
});
