import assert from "node:assert/strict";
import test from "node:test";

import {
  ERROR_TRANSLATION_KEYS,
  cleanTeamText,
  findMyTeam,
  formatMoment,
  getSafeRepositoryUrl,
  resolveJoinView,
  resolveSecretJoinView,
  shouldShowJoinAction,
  teamBelowMinimum,
  validateTeamForm,
} from "./state.js";

import ru from "../../locales/ru/translation.json" with { type: "json" };
import en from "../../locales/en/translation.json" with { type: "json" };
import zh from "../../locales/zh/translation.json" with { type: "json" };


test("каждый код ошибки бэкенда имеет ключ локализации", () => {
  const codes = [
    "access_denied",
    "missing_code",
    "oauth_exchange_failed",
    "oauth_not_configured",
    "invalid_state",
    "config",
    "provision_failed",
    "INVALID_TEMPLATE_CONFIG",
    "CREATE_VALIDATION_FAILED",
    "CREATE_FORBIDDEN",
    "RATE_LIMITED",
    "TEMPLATE_NOT_FOUND",
    "CREATE_FAILED",
    "INVITATIONS_FETCH_FAILED",
    "REINVITE_DELETE_FAILED",
    "INVITE_FAILED",
    "TEMPLATE_MUST_BE_PRIVATE",
    "FORK_TIMEOUT",
    "ACTIONS_ENABLE_FAILED",
    "NAME_TAKEN_BY_FOREIGN_REPO",
    "FORK_CHECK_FAILED",
    "join_not_found",
    "join_not_configured",
    "rate_limit",
    "request_timeout",
    "unknown",
  ];

  for (const code of codes) {
    assert.equal(
      typeof ERROR_TRANSLATION_KEYS[code],
      "string",
      `код ${code} должен иметь ключ локализации`
    );
  }

  // invalid_state - протухший/подделанный state, семантически совпадает с
  // истечением времени входа через GitHub.
  assert.equal(ERROR_TRANSLATION_KEYS.invalid_state, "join.errors.oauthStateExpired");
  // CREATE_FORBIDDEN - код, специфичный для #49, отдельный от общих ошибок
  // создания репозитория.
  assert.equal(ERROR_TRANSLATION_KEYS.CREATE_FORBIDDEN, "join.errors.createForbidden");
});


test("страница принимает только обычную ссылку репозитория github.com", () => {
  assert.equal(
    getSafeRepositoryUrl("https://github.com/test-org/test-repository"),
    "https://github.com/test-org/test-repository"
  );
  assert.equal(getSafeRepositoryUrl("https://example.com/test-org/repository"), null);
  assert.equal(getSafeRepositoryUrl("javascript:alert(1)"), null);
  assert.equal(getSafeRepositoryUrl("https://github.com/test-org/repository/issues"), null);
  assert.equal(getSafeRepositoryUrl("https://user:password@github.com/org/repo"), null);
  assert.equal(getSafeRepositoryUrl("https://github.com:444/org/repo"), null);
  assert.equal(getSafeRepositoryUrl("https://github.com/org/repo?tab=readme"), null);
  assert.equal(getSafeRepositoryUrl("https://github.com/org/repo#readme"), null);
  assert.equal(getSafeRepositoryUrl("https://github.com/org%2Frepo/other"), null);
});


test("повреждённая ссылка успеха оставляет кнопку повторного входа", () => {
  assert.equal(shouldShowJoinAction("success", null), true);
  assert.equal(
    shouldShowJoinAction("success", "https://github.com/org/repository"),
    false
  );
  assert.equal(shouldShowJoinAction("error", null), true);
});


test("каждый код ошибки командных эндпоинтов имеет ключ локализации", () => {
  const codes = [
    "NOT_A_TEAM_LAB",
    "LAB_NOT_CONFIGURED",
    "SESSION_REQUIRED",
    "TEAMS_UNAVAILABLE",
    "TEAM_NOT_FOUND",
    "ALREADY_IN_TEAM",
    "TEAM_FULL",
    "TEAM_LIMIT_REACHED",
    "TITLE_TAKEN",
    "INVALID_TITLE",
    "SLUG_RACE",
    "PROVISION_FAILED",
    "title_too_short",
    "title_too_long",
    "title_has_separator",
    "description_too_long",
  ];

  for (const code of codes) {
    assert.equal(
      typeof ERROR_TRANSLATION_KEYS[code],
      "string",
      `код ${code} должен иметь ключ локализации`
    );
  }
});


test("состояние экрана выбирается по данным backend, а не по адресной строке", () => {
  // Индивидуальная лаба - прежний экран
  assert.equal(
    resolveJoinView({ teamEnabled: false, teamsData: null, teamsError: null }),
    "individual"
  );

  // Пока список команд не пришёл - загрузка
  assert.equal(
    resolveJoinView({ teamEnabled: true, teamsData: null, teamsError: null }),
    "loading"
  );

  // Нет сессии - лендинг с кнопкой входа, а не ошибка
  assert.equal(
    resolveJoinView({ teamEnabled: true, teamsData: null, teamsError: "SESSION_REQUIRED" }),
    "landing"
  );

  // Любая другая ошибка - экран ошибки
  assert.equal(
    resolveJoinView({ teamEnabled: true, teamsData: null, teamsError: "TEAMS_UNAVAILABLE" }),
    "error"
  );

  // Авторизован, команды нет - выбор команды
  assert.equal(
    resolveJoinView({
      teamEnabled: true,
      teamsData: { my_team: null, teams: [] },
      teamsError: null,
    }),
    "picker"
  );

  // Авторизован и состоит в команде - карточка своей команды
  assert.equal(
    resolveJoinView({
      teamEnabled: true,
      teamsData: { my_team: "team-2", teams: [] },
      teamsError: null,
    }),
    "member"
  );
});


test("своя команда находится по slug из ответа backend", () => {
  const teamsData = {
    my_team: "team-2",
    teams: [
      { slug: "team-1", title: "Пингвины" },
      { slug: "team-2", title: "Тюлени" },
    ],
  };

  assert.equal(findMyTeam(teamsData).title, "Тюлени");
  assert.equal(findMyTeam({ my_team: null, teams: teamsData.teams }), null);
  assert.equal(findMyTeam(null), null);
  // Ссылка на несуществующую команду не должна ронять страницу
  assert.equal(findMyTeam({ my_team: "team-9", teams: teamsData.teams }), null);
});


test("клиентская валидация формы создания команды повторяет правила backend", () => {
  assert.equal(validateTeamForm("Пингвины", ""), null);
  assert.equal(validateTeamForm("  Пингвины  ", "  учим планировщик "), null);

  assert.equal(validateTeamForm("", ""), "title_too_short");
  assert.equal(validateTeamForm("ab", ""), "title_too_short");
  assert.equal(validateTeamForm("я".repeat(61), ""), "title_too_long");
  assert.equal(validateTeamForm("я".repeat(60), ""), null);
  assert.equal(validateTeamForm("Пингвины — лучшие", ""), "title_has_separator");
  assert.equal(validateTeamForm("Пингвины", "я".repeat(201)), "description_too_long");
  // Разделитель в описании допустим - разбор идёт по первому вхождению
  assert.equal(validateTeamForm("Пингвины", "первый — второй"), null);
});


test("схлопывание пробелов совпадает с очисткой на backend", () => {
  assert.equal(cleanTeamText("  Весёлые   пингвины  "), "Весёлые пингвины");
  assert.equal(cleanTeamText("Пингвины\nи тюлени"), "Пингвины и тюлени");
  assert.equal(cleanTeamText(null), "");
});


test("каждый код ошибки секретной ссылки имеет ключ локализации", () => {
  const codes = [
    "LINK_NOT_FOUND",
    "JOIN_NOT_OPEN",
    "JOIN_CLOSED",
    "LAB_MISCONFIGURED",
    "OAUTH_NOT_CONFIGURED",
  ];

  for (const code of codes) {
    assert.equal(
      typeof ERROR_TRANSLATION_KEYS[code],
      "string",
      `код ${code} должен иметь ключ локализации`
    );
  }
});


test("состояния секретной ссылки переведены на все языки", () => {
  const keys = ["notOpen", "notOpenAt", "closed", "closedAt"];
  const errorKeys = ["linkNotFound", "notOpen", "closed"];

  for (const [language, translation] of [["ru", ru], ["en", en], ["zh", zh]]) {
    for (const key of keys) {
      assert.equal(
        typeof translation.join.secret[key],
        "string",
        `${language}: join.secret.${key}`
      );
    }
    for (const key of errorKeys) {
      assert.equal(
        typeof translation.join.errors[key],
        "string",
        `${language}: join.errors.${key}`
      );
    }
    assert.equal(typeof translation.adminLabs.join.copy, "string", `${language}: adminLabs.join.copy`);
    assert.equal(
      typeof translation.adminLabs.columns.joinLink,
      "string",
      `${language}: adminLabs.columns.joinLink`
    );
  }
});


test("экран секретной ссылки выбирается по ответу backend", () => {
  // Пока ответа нет - загрузка
  assert.equal(resolveSecretJoinView({ lab: null, loadError: null }), "loading");
  // Работа ещё не открыта: это не ошибка, а отдельный экран со временем открытия
  assert.equal(resolveSecretJoinView({ lab: null, loadError: "JOIN_NOT_OPEN" }), "not_open");
  // Отозванная или испорченная ссылка - обычная ошибка
  assert.equal(resolveSecretJoinView({ lab: null, loadError: "LINK_NOT_FOUND" }), "error");
  // Открыта и закрыта - разные экраны, но вход доступен в обоих
  assert.equal(resolveSecretJoinView({ lab: { join_state: "open" }, loadError: null }), "open");
  assert.equal(resolveSecretJoinView({ lab: { join_state: "closed" }, loadError: null }), "closed");
});


test("момент открытия показывается читаемо, а мусор не показывается вовсе", () => {
  assert.equal(formatMoment(null), null);
  assert.equal(formatMoment("не дата"), null);
  assert.equal(typeof formatMoment("2026-10-15T10:00:00+03:00", "ru"), "string");
});


test("teamBelowMinimum: считаются только принявшие приглашение", () => {
  const team = { members: ["a", "b"], pending: ["c"] };
  assert.deepEqual(teamBelowMinimum(team, 4), { min: 4, members: 2, pending: 1 });
  assert.equal(teamBelowMinimum(team, 2), null);
  assert.equal(teamBelowMinimum(team, null), null);
  assert.equal(teamBelowMinimum({ ...team, members_unknown: true }, 4), null);
  assert.deepEqual(teamBelowMinimum({ members: [] }, 1), { min: 1, members: 0, pending: 0 });
});
