import { useEffect, useState } from "react";
import { useLocation } from "react-router-dom";
import { useTranslation } from "react-i18next";
import {
  fetchCourseDetails,
  fetchGradingIdentity,
  gradeLab,
  logoutStudent,
  registerAndCheck,
  studentLoginUrl,
} from "../../api";
import { CardTitle, colors } from "../../../theme";
import { ListContainer } from "../group-list/styled";
import { Input, InputContainer, RegistrationButton } from "./styled";
import { ButtonBack } from "../course-list/styled";
import { Breadcrumb } from "../breadcrumb";
import { LinkButton, QueueLink } from "../queue/styled";
import { courseHasQueue, queuePagePath, shouldOfferQueue } from "../queue/state";
import { formMode, registrationBody } from "./state";

const noteStyle = {
  fontSize: "14px",
  color: colors.textSecondary,
  margin: "0 0 12px",
  lineHeight: 1.4,
};

export const RegistrationForm = ({ courseId, groupId, labId, onBack }) => {
  const [formState, setFormState] = useState({
    surname: "",
    name: "",
    patronymic: "",
    github: "",
  });

  const [checkResult, setCheckResult] = useState(null);
  const [isLoading, setIsLoading] = useState(false);
  const [offerQueue, setOfferQueue] = useState(false);
  // Ответ /me: кто вошёл через GitHub и есть ли он уже в таблице группы.
  const [identity, setIdentity] = useState(undefined);
  const { t } = useTranslation();
  const location = useLocation();
  const mode = formMode(identity);

  useEffect(() => {
    let cancelled = false;
    fetchGradingIdentity(courseId, groupId).then((data) => {
      if (!cancelled) setIdentity(data);
    });
    return () => {
      cancelled = true;
    };
  }, [courseId, groupId]);

  // Автопредложение встать в очередь после успешной проверки. Записывается
  // студент всё равно сам, после входа через GitHub, по обычным правилам.
  const offerQueueIfEnabled = (gradeResponse) => {
    if (!shouldOfferQueue(gradeResponse)) return;
    fetchCourseDetails(courseId)
      .then((details) => {
        setOfferQueue(courseHasQueue(details));
      })
      .catch(() => setOfferQueue(false));
  };

  const handleChange = (e) => {
    setFormState({ ...formState, [e.target.name]: e.target.value });
  };

  const showGradeResult = (gradeResponse) => {
    offerQueueIfEnabled(gradeResponse);
    if (gradeResponse.status === "updated") {
      setCheckResult({
        type: "success",
        message: gradeResponse.message,
        result: gradeResponse.result,
        passed: gradeResponse.passed,
        checks: gradeResponse.checks,
        score: gradeResponse.score,
      });
    } else if (gradeResponse.status === "rejected") {
      setCheckResult({
        type: "warning",
        message: gradeResponse.message,
        currentGrade: gradeResponse.current_grade,
        passed: gradeResponse.passed,
        checks: gradeResponse.checks,
        score: gradeResponse.score,
      });
    } else if (gradeResponse.status === "pending") {
      setCheckResult({
        type: "info",
        message: gradeResponse.message,
      });
    } else {
      setCheckResult({
        type: "info",
        message: gradeResponse.message || "Проверка завершена",
      });
    }
  };

  const handleSubmit = async () => {
    setIsLoading(true);
    setCheckResult(null);
    setOfferQueue(false);

    try {
      if (mode === "oneClick") {
        // Логин уже сопоставлен с ФИО в таблице: проверка без формы.
        showGradeResult(await gradeLab(courseId, groupId, labId, ""));
        return;
      }

      const registerResponse = await registerAndCheck(courseId, groupId, registrationBody(formState, mode));

      if (registerResponse.status === "conflict") {
        setCheckResult({
          type: "error",
          message: registerResponse.message,
        });
        return;
      }

      if (
        registerResponse.status === "registered" ||
        registerResponse.status === "already_registered"
      ) {
        // Вошедший студент проверяет свой логин из входа, остальные - введённый.
        const github = mode === "nameOnly" ? "" : formState.github;
        showGradeResult(await gradeLab(courseId, groupId, labId, github));
        if (mode === "nameOnly") {
          // В следующий раз форма уже не нужна.
          fetchGradingIdentity(courseId, groupId).then(setIdentity);
        }
        return;
      }

      setCheckResult({
        type: "warning",
        message: "Неизвестный ответ от сервера",
      });
    } catch (error) {
      console.error("Ошибка:", error);
      setCheckResult({
        type: "error",
        message: error.message || "Произошла ошибка, попробуйте снова.",
      });
    } finally {
      setIsLoading(false);
    }
  };

  const handleLogout = async () => {
    try {
      await logoutStudent();
    } catch (error) {
      setCheckResult({ type: "error", message: error.message });
      return;
    }
    setCheckResult(null);
    setIdentity({ login: null });
  };

  const loginHref = studentLoginUrl(`${location.pathname}${location.search}`);
  const signedInAs = identity && identity.login && (
    <>
      Вы вошли через GitHub как <strong>{identity.login}</strong>
    </>
  );
  const logoutButton = (
    <LinkButton type="button" onClick={handleLogout} disabled={isLoading}>
      Выйти
    </LinkButton>
  );

  const nameFields = (
    <>
      <Input
        type="text"
        name="surname"
        placeholder="Фамилия"
        value={formState.surname}
        onChange={handleChange}
      />
      <Input
        type="text"
        name="name"
        placeholder="Имя"
        value={formState.name}
        onChange={handleChange}
      />
      <Input
        type="text"
        name="patronymic"
        placeholder="Отчество"
        value={formState.patronymic}
        onChange={handleChange}
      />
    </>
  );

  const submitLabel = isLoading
    ? "Проверка..."
    : mode === "oneClick"
      ? "Запустить проверку"
      : "Зарегистрироваться и запустить проверку";
  const canSubmit = mode === "oneClick" || mode === "nameOnly" || mode === "anonymous";

  return (
    <ListContainer $fitPhone={offerQueue}>
      <ButtonBack onClick={onBack}>← Назад</ButtonBack>
      <Breadcrumb courseId={courseId} groupId={groupId} labId={labId} />
      <CardTitle>Запуск проверки</CardTitle>

      {mode === "loading" && <p style={noteStyle}>Загрузка…</p>}

      {mode === "anonymous" && (
        <>
          <p style={noteStyle}>
            Войдите через GitHub — тогда в следующий раз заполнять форму не придётся. Или заполните её
            целиком, как раньше.
          </p>
          <RegistrationButton
            type="button"
            onClick={() => window.location.assign(loginHref)}
            style={{ marginBottom: "16px" }}
          >
            Войти через GitHub
          </RegistrationButton>
          <InputContainer>
            {nameFields}
            <Input
              type="text"
              name="github"
              placeholder="GitHub-аккаунт (имя пользователя)"
              value={formState.github}
              onChange={handleChange}
            />
          </InputContainer>
        </>
      )}

      {mode === "oneClick" && (
        <p style={noteStyle}>
          {signedInAs}
          {identity.name ? <> ({identity.name})</> : null}. {logoutButton}
        </p>
      )}

      {mode === "nameOnly" && (
        <>
          <p style={noteStyle}>
            {signedInAs}. Этот аккаунт ещё не привязан к студенту группы {groupId}: укажите ФИО так, как
            оно записано в списке группы. Это нужно один раз. {logoutButton}
          </p>
          <InputContainer>{nameFields}</InputContainer>
        </>
      )}

      {mode === "otherGroup" && (
        <p style={noteStyle}>
          {signedInAs}. Этот аккаунт привязан к студенту группы <strong>{identity.group}</strong>, а не{" "}
          {groupId}. Вернитесь назад и выберите свою группу. Если группа указана верно, обратитесь к
          преподавателю. {logoutButton}
        </p>
      )}

      {mode === "ambiguous" && (
        <p style={noteStyle}>
          {signedInAs}. Этот аккаунт встречается в таблице курса несколько раз — обратитесь к
          преподавателю. {logoutButton}
        </p>
      )}

      {canSubmit && (
        <RegistrationButton onClick={handleSubmit} disabled={isLoading}>
          {submitLabel}
        </RegistrationButton>
      )}

      {checkResult && (
        <div style={{
          marginTop: "20px",
          padding: "16px",
          borderRadius: "8px",
          backgroundColor:
            checkResult.type === "success" ? "#e8f5e9" :
            checkResult.type === "error" ? "#ffebee" :
            checkResult.type === "warning" ? "#fff3e0" : "#e3f2fd",
          border: `1px solid ${
            checkResult.type === "success" ? colors.save :
            checkResult.type === "error" ? colors.error :
            checkResult.type === "warning" ? colors.edit : colors.cancel
          }`,
        }}>
          <div style={{
            fontSize: "16px",
            fontWeight: "500",
            marginBottom: "12px",
            color: colors.textPrimary,
            whiteSpace: "pre-line",
          }}>
            {checkResult.message}
          </div>

          {checkResult.passed && (
            <div style={{
              fontSize: "14px",
              marginBottom: "8px",
              color: colors.textSecondary,
            }}>
              {checkResult.passed}
            </div>
          )}

          {checkResult.result && (
            <div style={{
              fontSize: "14px",
              marginBottom: "8px",
              color: colors.textSecondary,
            }}>
              Результат: <strong>{checkResult.result}</strong>
            </div>
          )}

          {checkResult.score && (
            <div style={{
              fontSize: "14px",
              marginBottom: "8px",
              color: colors.textSecondary,
            }}>
              Баллы: <strong>{checkResult.score}</strong>
            </div>
          )}

          {checkResult.currentGrade && (
            <div style={{
              fontSize: "14px",
              marginBottom: "8px",
              color: colors.textSecondary,
            }}>
              Текущая оценка: <strong>{checkResult.currentGrade}</strong>
            </div>
          )}

          {offerQueue && (
            <div style={{
              display: "flex",
              flexDirection: "column",
              alignItems: "flex-start",
              gap: "8px",
              margin: "12px 0",
              fontSize: "14px",
              color: colors.textSecondary,
            }}>
              <span>{t("queue.offer.text")}</span>
              {/* В ссылке short-name: интерфейс проверки адресует работу им,
                  страница очереди принимает и short-name, и ключ конфига. */}
              <QueueLink to={queuePagePath(courseId, labId)} style={{ alignSelf: "flex-start" }}>
                {t("queue.offer.button")}
              </QueueLink>
            </div>
          )}

          {checkResult.checks && checkResult.checks.length > 0 && (
            <div style={{ marginTop: "12px" }}>
              <div style={{
                fontSize: "14px",
                fontWeight: "500",
                marginBottom: "8px",
                color: colors.textPrimary,
              }}>
                Детали проверок:
              </div>
              {checkResult.checks.map((check, index) => (
                <div key={index} style={{
                  fontSize: "13px",
                  marginBottom: "4px",
                  color: colors.textSecondary,
                  fontFamily: "monospace",
                }}>
                  {check}
                </div>
              ))}
            </div>
          )}
        </div>
      )}
    </ListContainer>
  );
};
