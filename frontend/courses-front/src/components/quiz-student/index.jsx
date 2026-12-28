import { useCallback, useEffect, useRef, useState } from "react";
import { useParams, useSearchParams } from "react-router-dom";
import { useTranslation } from "react-i18next";
import { QuizMarkdown } from "../quiz-markdown";
import { Calculator } from "./Calculator";
import { toggleSign } from "./calc";
import {
  AnswerButton,
  AnswerInput,
  Card,
  Countdown,
  Hint,
  OfflineBadge,
  Page,
  PrimaryButton,
  QuestionText,
  SignButton,
  Status,
  Title,
} from "./styled";

// Квиз на телефоне студента (docs/QUIZ_PLAN.md §10.1). Состояние приходит по
// SSE полным снимком; отсчёт только отображается - время решает сервер.

const API = "/api/v1/quiz";

// Ошибки backend приходят стабильными кодами - переводим сами.
const errorKey = (code) => `quiz.errors.${code}`;

const isChoice = (kind) => !kind || kind === "single" || kind === "multiple";
// Taps this soon after a question appears are ignored: a tap meant for the
// previous screen would otherwise land on the new question's buttons.
const TAP_GUARD_MS = 500;
// The server sends an event or a ping at least every 5 s (SSE_PING_SECONDS);
// after this long without one the connection is dead without an error (a
// sleeping phone, the hall's Wi-Fi) - reconnect instead of freezing the timer.
const SSE_SILENCE_MS = 12000;
// Coming back to the page after this long without an event - reconnect at once
const SSE_STALE_ON_RETURN_MS = 6000;

export const QuizStudent = () => {
  const { code } = useParams();
  const [searchParams] = useSearchParams();
  const { t } = useTranslation();

  const [info, setInfo] = useState(null);       // GET /quiz/{code}
  const [snapshot, setSnapshot] = useState(null); // SSE
  const [error, setError] = useState(
    searchParams.get("error") || searchParams.get("login_error") ? "oauth_failed" : null
  );
  const [notInCourse, setNotInCourse] = useState(false);
  const [offline, setOffline] = useState(false);
  const [pending, setPending] = useState(false);
  // "Не показывать меня в рейтинге": remembered on this phone for later quizzes
  const [hidden, setHidden] = useState(() => {
    try {
      return window.localStorage.getItem("quizHidden") === "1";
    } catch {
      return false;
    }
  });
  const [localAnswer, setLocalAnswer] = useState(null); // {question, answer}
  // Not sent yet: ticked options (multiple choice) / typed text, per question
  const [draft, setDraft] = useState({ question: null, picked: [], typed: "" });
  const [remaining, setRemaining] = useState(0);
  const deadlineRef = useRef(null);

  const load = useCallback(async () => {
    try {
      const response = await fetch(`${API}/${encodeURIComponent(code)}`, { credentials: "include" });
      if (response.status === 404) {
        setError("not_found");
        return null;
      }
      const data = await response.json();
      setInfo(data);
      return data;
    } catch {
      setError("network");
      return null;
    }
  }, [code]);

  // 1. Who am I, what is the quiz; 2. join if signed in.
  useEffect(() => {
    let cancelled = false;
    (async () => {
      const data = await load();
      if (cancelled || !data || !data.logged_in || data.joined) return;
      if (data.state === "finished" || data.state === "cancelled") return;
      const response = await fetch(`${API}/${encodeURIComponent(code)}/join`, {
        method: "POST",
        credentials: "include",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ hidden }),
      });
      if (cancelled) return;
      if (response.ok) {
        setInfo((prev) => ({ ...prev, joined: true }));
      } else {
        const body = await response.json().catch(() => ({}));
        if (body.detail === "NOT_IN_COURSE") setNotInCourse(true);
        else setError(body.detail || "unknown");
      }
    })();
    return () => {
      cancelled = true;
    };
    // Joins once; a later change of `hidden` goes through /visibility instead.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [code, load]);

  // 3. Live state over SSE once joined. EventSource reconnects by itself after
  // an error, but not after a silently dead connection - hence the watchdog.
  const joined = info && info.joined;
  useEffect(() => {
    if (!joined) return undefined;
    let source = null;
    let version = -1;
    let lastSeen = Date.now();
    let ended = false;
    const seen = () => {
      lastSeen = Date.now();
      setOffline(false);
    };
    const connect = () => {
      if (source) source.close();
      // A new stream starts with the full current snapshot
      version = -1;
      lastSeen = Date.now();
      source = new EventSource(`${API}/${encodeURIComponent(code)}/events`, { withCredentials: true });
      source.onmessage = (event) => {
        seen();
        const data = JSON.parse(event.data);
        if (data.version < version) return;
        version = data.version;
        setSnapshot(data);
        const left = data.state === "question" ? data.remaining_ms : data.state === "reveal" ? data.next_in_ms : null;
        deadlineRef.current = left !== null && left !== undefined ? Date.now() + left : null;
        setRemaining(left || 0);
        if (data.state === "finished" || data.state === "cancelled") {
          ended = true;
          source.close();
        }
      };
      source.addEventListener("ping", seen);
      source.onerror = () => setOffline(true);
    };
    const silence = () => Date.now() - lastSeen;
    connect();
    const watchdog = setInterval(() => {
      if (!ended && silence() > SSE_SILENCE_MS) {
        setOffline(true);
        connect();
      }
    }, 2000);
    const onReturn = () => {
      if (!ended && document.visibilityState === "visible" && silence() > SSE_STALE_ON_RETURN_MS) connect();
    };
    document.addEventListener("visibilitychange", onReturn);
    window.addEventListener("focus", onReturn);
    window.addEventListener("online", onReturn);
    return () => {
      clearInterval(watchdog);
      document.removeEventListener("visibilitychange", onReturn);
      window.removeEventListener("focus", onReturn);
      window.removeEventListener("online", onReturn);
      if (source) source.close();
    };
  }, [code, joined]);

  // The page going to the background during an open question (another app,
  // another tab) and coming back - for the teacher's results only.
  const openQuestionRef = useRef(false);
  openQuestionRef.current = !!(snapshot && snapshot.state === "question" && snapshot.answer == null);
  // When the current question appeared on this screen (TAP_GUARD_MS)
  const shownRef = useRef({ key: null, at: 0 });
  const questionKey = snapshot && snapshot.state === "question" ? snapshot.question : null;
  if (shownRef.current.key !== questionKey) shownRef.current = { key: questionKey, at: Date.now() };
  const tooEarly = () => Date.now() - shownRef.current.at < TAP_GUARD_MS;
  useEffect(() => {
    if (!joined) return undefined;
    let away = false;
    const post = (value) =>
      fetch(`${API}/${encodeURIComponent(code)}/focus`, {
        method: "POST",
        credentials: "include",
        keepalive: true,
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ away: value }),
      }).catch(() => {});
    const send = (value) => {
      if (away === value) return;
      if (value && !openQuestionRef.current) return;
      away = value;
      post(value);
    };
    // The page is open again - after a reload the old page reported leaving
    // (pagehide), and no focus event comes on load to report the return.
    if (document.visibilityState === "visible") post(false);
    const onVisibility = () => send(document.visibilityState === "hidden");
    const onBlur = () => send(true);
    const onFocus = () => send(false);
    const onPageHide = () => send(true);
    document.addEventListener("visibilitychange", onVisibility);
    window.addEventListener("blur", onBlur);
    window.addEventListener("focus", onFocus);
    window.addEventListener("pagehide", onPageHide);
    return () => {
      document.removeEventListener("visibilitychange", onVisibility);
      window.removeEventListener("blur", onBlur);
      window.removeEventListener("focus", onFocus);
      window.removeEventListener("pagehide", onPageHide);
    };
  }, [code, joined]);

  // Countdown display only.
  useEffect(() => {
    const timer = setInterval(() => {
      if (deadlineRef.current) setRemaining(Math.max(0, deadlineRef.current - Date.now()));
    }, 200);
    return () => clearInterval(timer);
  }, []);

  const toggleHidden = async (value) => {
    setHidden(value);
    try {
      window.localStorage.setItem("quizHidden", value ? "1" : "0");
    } catch {
      // private mode - the choice still applies to this quiz
    }
    await fetch(`${API}/${encodeURIComponent(code)}/visibility`, {
      method: "POST",
      credentials: "include",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ hidden: value }),
    }).catch(() => {});
  };

  // payload: {option} | {options: [...]} | {value: "..."} - by the question's kind
  const answer = async (payload) => {
    if (!snapshot || pending) return;
    setPending(true);
    try {
      const response = await fetch(`${API}/${encodeURIComponent(code)}/answer`, {
        method: "POST",
        credentials: "include",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ question: snapshot.question, ...payload }),
      });
      if (response.ok) {
        const given = "option" in payload ? payload.option : "options" in payload ? [...payload.options].sort((a, b) => a - b) : payload.value.trim();
        setLocalAnswer({ question: snapshot.question, answer: given });
      } else {
        const body = await response.json().catch(() => ({}));
        setError(body.detail || "unknown");
        setTimeout(() => setError(null), 4000);
      }
    } catch {
      setError("network");
    } finally {
      setPending(false);
    }
  };

  // ---------------------------------------------------------------------

  if (error === "not_found") {
    return (
      <Page>
        <Card>
          <Status>{t("quiz.errors.not_found")}</Status>
        </Card>
      </Page>
    );
  }
  if (!info) return <Page><Card><Hint>{t("quiz.loading")}</Hint></Card></Page>;

  const header = (
    <>
      <Hint>{info.course}</Hint>
      <Title>{info.title}</Title>
    </>
  );

  if (!info.joined && info.in_room && !info.join_open) {
    return (
      <Page>
        <Card>
          {header}
          <Status>{t("quiz.errors.JOIN_CLOSED")}</Status>
        </Card>
      </Page>
    );
  }

  if (!info.logged_in) {
    return (
      <Page>
        <Card>
          {header}
          {error && <Hint $error>{t(errorKey(error))}</Hint>}
          <Hint>{t("quiz.signInHint")}</Hint>
          <PrimaryButton
            onClick={() => {
              window.location.href = `${API}/login/start?code=${encodeURIComponent(code)}`;
            }}
          >
            {t("quiz.signIn")}
          </PrimaryButton>
        </Card>
      </Page>
    );
  }

  if (notInCourse) {
    return (
      <Page>
        <Card>
          {header}
          <Status>{t("quiz.errors.NOT_IN_COURSE")}</Status>
          <Hint>{t("quiz.notInCourseHint", { login: info.login })}</Hint>
          <PrimaryButton as="a" href={`/course/${encodeURIComponent(info.course_id)}`}>
            {t("quiz.register")}
          </PrimaryButton>
        </Card>
      </Page>
    );
  }

  const s = snapshot || info;
  const answered =
    s.answer !== undefined && s.answer !== null
      ? s.answer
      : localAnswer && localAnswer.question === s.question
        ? localAnswer.answer
        : null;
  const kind = s.kind || "single";
  const current = draft.question === s.question ? draft : { question: s.question, picked: [], typed: "" };
  const updateDraft = (change) => setDraft({ ...current, ...change });
  const open = s.state === "question" && answered === null && !s.closed;
  const correctList = Array.isArray(s.correct) ? s.correct : [s.correct];
  const mineList = Array.isArray(answered) ? answered : answered === null ? [] : [answered];
  // Picked or typed but "Ответить" not pressed yet - it is not an answer until then
  const unsent = open && kind !== "single" && (kind === "multiple" ? current.picked.length > 0 : !!current.typed.trim());
  const lastSeconds = unsent && remaining > 0 && remaining <= 5000;
  const submitReminder = lastSeconds && <Hint $error style={{ fontWeight: 700, fontSize: 16 }}>{t("quiz.submitNow")}</Hint>;

  const precisionHint = () => {
    if (!s.precision) return null;
    if (s.precision.tolerance) return t("quiz.precisionTolerance", { tolerance: s.precision.tolerance });
    return s.precision.decimals ? t("quiz.precisionDecimals", { digits: s.precision.decimals }) : t("quiz.precisionInteger");
  };

  const revealStatus = () => {
    if (answered === null) return t("quiz.noAnswer");
    if (s.answered_correctly) return t("quiz.correct");
    if (kind === "multiple" && s.credit > 0) return t("quiz.partial", { percent: Math.round(s.credit * 100) });
    return t("quiz.wrong");
  };

  const noCopy = (e) => {
    if (e.target && e.target.tagName === "INPUT") return;
    e.preventDefault();
  };
  return (
    <Page onCopy={noCopy} onCut={noCopy} onContextMenu={noCopy}>
      <Card>
        {offline && <OfflineBadge>{t("quiz.reconnecting")}</OfflineBadge>}
        {header}
        {error && error !== "oauth_failed" && <Hint $error>{t(errorKey(error), { defaultValue: error })}</Hint>}

        {s.state === "lobby" && <Status>{t("quiz.waiting")}</Status>}
        {s.focus_rule && (s.state === "lobby" || s.state === "question") && !s.closed && (
          <Hint $error>
            {s.state === "question" && kind === "number" && !s.calculator ? t("quiz.focusRuleNumber") : t("quiz.focusRule")}
            {s.state === "lobby" && s.number_open && (
              <>
                <br />
                {t("quiz.focusRuleCalc")}
              </>
            )}
          </Hint>
        )}
        {s.closed && <Status style={{ color: "#c62828" }}>{t("quiz.closedAway")}</Status>}

        {(s.state === "question" || s.state === "reveal") && (s.options || !isChoice(kind)) && (
          <>
            <Hint>{t("quiz.questionOf", { n: s.question + 1, total: s.total })}</Hint>
            {s.state === "question" && <Countdown>{Math.ceil(remaining / 1000)}</Countdown>}
            {s.text ? (
              <QuestionText>
                <QuizMarkdown>{s.text}</QuizMarkdown>
              </QuestionText>
            ) : (
              <Hint>{t("quiz.questionOnScreen")}</Hint>
            )}
            {s.values && (
              <QuestionText>
                <Hint>{t("quiz.yourValues")}</Hint>
                {s.values.map((v) => (
                  <div key={v.name} style={{ fontSize: 22 }}>
                    {v.name} = <strong>{v.value}</strong>
                  </div>
                ))}
              </QuestionText>
            )}
            {kind === "multiple" && s.state === "question" && answered === null && <Hint>{t("quiz.pickAll")}</Hint>}
            {isChoice(kind) &&
              s.options.map((option) => {
                const isCorrect = s.state === "reveal" && correctList.includes(option.id);
                const isMine = mineList.includes(option.id) || (answered === null && current.picked.includes(option.id));
                return (
                  <AnswerButton
                    key={option.id}
                    disabled={!open || pending}
                    $mine={isMine}
                    $correct={isCorrect}
                    $wrong={s.state === "reveal" && isMine && !isCorrect}
                    onClick={() => {
                      if (tooEarly()) return;
                      if (kind !== "multiple") {
                        answer({ option: option.id });
                        return;
                      }
                      const picked = current.picked.includes(option.id)
                        ? current.picked.filter((id) => id !== option.id)
                        : [...current.picked, option.id];
                      updateDraft({ picked });
                    }}
                  >
                    {kind === "multiple" && <span aria-hidden="true">{isMine ? "☑ " : "☐ "}</span>}
                    <QuizMarkdown inline>{option.text}</QuizMarkdown>
                  </AnswerButton>
                );
              })}
            {kind === "multiple" && open && (
              <>
                {unsent && !lastSeconds && <Hint>{t("quiz.pickedUnsent", { count: current.picked.length })}</Hint>}
                {submitReminder}
                <PrimaryButton
                  $attention={unsent}
                  disabled={current.picked.length === 0 || pending}
                  onClick={() => !tooEarly() && answer({ options: current.picked })}
                >
                  {t("quiz.submit")}
                </PrimaryButton>
              </>
            )}
            {!isChoice(kind) && (
              <form
                style={{ display: "flex", flexDirection: "column", gap: 10 }}
                onSubmit={(e) => {
                  e.preventDefault();
                  if (open && current.typed.trim() && !tooEarly()) answer({ value: current.typed });
                }}
              >
                {precisionHint() && open && <Hint>{precisionHint()}</Hint>}
                <div style={{ display: "flex", gap: 8 }}>
                  <AnswerInput
                    style={{ flex: 1, minWidth: 0 }}
                    type="text"
                    inputMode={kind === "number" ? "decimal" : "text"}
                    autoComplete="off"
                    autoCapitalize="off"
                    spellCheck={false}
                    maxLength={100}
                    placeholder={t(kind === "number" ? "quiz.numberPlaceholder" : "quiz.textPlaceholder")}
                    value={answered !== null ? String(answered) : current.typed}
                    disabled={!open || pending}
                    $correct={s.state === "reveal" && s.answered_correctly}
                    $wrong={s.state === "reveal" && answered !== null && !s.answered_correctly}
                    onChange={(e) => updateDraft({ typed: e.target.value })}
                  />
                  {kind === "number" && open && (
                    <SignButton
                      type="button"
                      aria-label={t("quiz.toggleSign")}
                      title={t("quiz.toggleSign")}
                      disabled={pending}
                      onClick={() => updateDraft({ typed: toggleSign(current.typed) })}
                    >
                      ±
                    </SignButton>
                  )}
                </div>
                {open && kind === "number" && s.calculator && (
                  <Calculator key={s.question} disabled={pending} onResult={(value) => updateDraft({ typed: value })} />
                )}
                {submitReminder}
                {open && (
                  <PrimaryButton type="submit" $attention={unsent} disabled={!current.typed.trim() || pending}>
                    {t("quiz.submit")}
                  </PrimaryButton>
                )}
                {s.state === "reveal" && !s.answered_correctly && s.correct !== undefined && (
                  <Status>{t("quiz.correctAnswer", { answer: s.correct })}</Status>
                )}
              </form>
            )}
            {s.state === "question" && answered !== null && <Status>{t("quiz.accepted")}</Status>}
            {s.state === "reveal" && <Status>{revealStatus()}</Status>}
            {s.state === "reveal" && s.place && <Hint>{t("quiz.place", { place: s.place, of: s.of })}</Hint>}
            {s.state === "reveal" && s.next_in_ms !== null && s.next_in_ms !== undefined && s.question + 1 < s.total && (
              <Hint>{t("quiz.nextIn", { seconds: Math.ceil(remaining / 1000) })}</Hint>
            )}
          </>
        )}

        {s.state === "finished" && (
          <>
            <Status>{t("quiz.finished")}</Status>
            {s.score !== undefined && (
              <Title>{t("quiz.score", { score: s.score, max: s.max_points })}</Title>
            )}
            {s.place && <Status>{t("quiz.place", { place: s.place, of: s.of })}</Status>}
          </>
        )}
        {s.state === "cancelled" && <Status>{t("quiz.cancelled")}</Status>}
        {s.state !== "finished" && s.state !== "cancelled" && (
          <label style={{ fontSize: 13, color: "#777", display: "flex", gap: 6, justifyContent: "center", marginTop: 8 }}>
            <input type="checkbox" checked={hidden} onChange={(e) => toggleHidden(e.target.checked)} />
            {t("quiz.hideMe")}
          </label>
        )}
      </Card>
    </Page>
  );
};
