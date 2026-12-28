import { useEffect, useState } from "react";
import { Navigate, useLocation, useNavigate } from "react-router-dom";
import { useTranslation } from "react-i18next";
import { adminLoginPath } from "./Queue/state";

// Кто вошёл в админку: данные /admin/check-auth (логин, роль, способ входа).
const AdminHeader = ({ identity }) => {
  const { t } = useTranslation();
  const navigate = useNavigate();

  const handleLogout = async () => {
    try {
      await fetch("/api/v1/admin/logout", { method: "POST", credentials: "include" });
    } finally {
      navigate("/admin", { replace: true });
    }
  };

  return (
    <div
      style={{
        position: "fixed",
        top: 16,
        left: 16,
        zIndex: 3100,
        display: "flex",
        alignItems: "center",
        gap: "8px",
        padding: "6px 10px",
        borderRadius: "6px",
        backgroundColor: "#f5f5f5",
        border: "1px solid #ddd",
        fontSize: "13px",
        color: "#333",
        // Не заезжать под выбор языка справа на узком экране
        maxWidth: "calc(100vw - 180px)",
        boxSizing: "border-box",
      }}
    >
      <span style={{ overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap", minWidth: 0 }}>
        {t("adminAuth.signedInAs", { login: identity.login })} ·{" "}
        {t(`adminAuth.roles.${identity.role}`, { defaultValue: identity.role })}
      </span>
      <button
        type="button"
        onClick={handleLogout}
        style={{
          background: "#3c3c43",
          color: "#fff",
          border: "none",
          borderRadius: "4px",
          padding: "4px 8px",
          cursor: "pointer",
          fontSize: "12px",
          flexShrink: 0,
        }}
      >
        {t("adminAuth.logout")}
      </button>
    </div>
  );
};

const RETRY_MS = 3000;

export const ProtectedRoute = ({ children, returnHere = false }) => {
  const { t } = useTranslation();
  const location = useLocation();
  // undefined - проверка идёт, null - не вошёл, объект - кто вошёл
  const [identity, setIdentity] = useState(undefined);
  // Сервер не ответил (перезапуск после выкатки, сеть): это не «не вошёл»,
  // сессия в cookie может быть действительна - повторяем проверку.
  const [unavailable, setUnavailable] = useState(false);
  const [attempt, setAttempt] = useState(0);

  useEffect(() => {
    let cancelled = false;
    let timer = null;
    const retry = () => {
      setUnavailable(true);
      timer = setTimeout(() => setAttempt((n) => n + 1), RETRY_MS);
    };
    fetch("/api/v1/admin/check-auth", {
      credentials: "include",
    })
      .then(async (res) => {
        if (cancelled) return;
        if (res.status === 401 || res.status === 403) {
          setIdentity(null);
          return;
        }
        if (!res.ok) {
          retry();
          return;
        }
        const data = await res.json().catch(() => null);
        if (cancelled) return;
        if (data && data.authenticated) {
          setUnavailable(false);
          setIdentity(data);
        } else {
          setIdentity(null);
        }
      })
      .catch(() => {
        if (!cancelled) retry();
      });
    return () => {
      cancelled = true;
      if (timer) clearTimeout(timer);
    };
  }, [attempt]);

  if (identity === undefined) {
    return <div>{unavailable ? t("adminAuth.serverUnavailable") : t("adminAuth.checking")}</div>;
  }

  // Страница очереди: после входа преподаватель возвращается на неё (?next=).
  if (!identity && returnHere) return <Navigate to={adminLoginPath(location.pathname + location.search)} replace />;
  if (!identity) return <Navigate to="/admin" replace />;

  return (
    <>
      <AdminHeader identity={identity} />
      {children}
    </>
  );
};
