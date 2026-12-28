/**
 * Что показывает форма проверки вошедшему через GitHub студенту
 * (ответ GET /courses/{c}/groups/{g}/me):
 *   loading    - ответа ещё нет;
 *   anonymous  - не вошёл: кнопка входа и полная форма, как раньше;
 *   oneClick   - логин уже в таблице этой группы: только «Запустить проверку»;
 *   nameOnly   - вошёл, но не зарегистрирован: ФИО, логин берётся из входа;
 *   otherGroup - логин привязан к студенту другой группы;
 *   ambiguous  - логин в таблице несколько раз.
 */
export function formMode(identity) {
  if (identity === undefined) return "loading";
  if (!identity || !identity.login) return "anonymous";
  if (identity.registered === true) return "oneClick";
  if (identity.group) return "otherGroup";
  if (identity.error === "STUDENT_AMBIGUOUS") return "ambiguous";
  return "nameOnly";
}

// Данные регистрации: вошедший студент логин не вводит - сервер возьмёт его из входа.
export function registrationBody(formState, mode) {
  if (mode === "nameOnly") {
    const rest = { ...formState };
    delete rest.github;
    return rest;
  }
  return formState;
}
