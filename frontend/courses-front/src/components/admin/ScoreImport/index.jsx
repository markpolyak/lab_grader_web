import { useEffect, useMemo, useState } from "react";
import { useNavigate, useParams } from "react-router-dom";
import { useTranslation } from "react-i18next";
import {
  Alert,
  Button,
  Checkbox,
  FormControlLabel,
  MenuItem,
  Snackbar,
  Tab,
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableRow,
  Tabs,
  TextField,
} from "@mui/material";
import { BackButton, Container, PageTitle, Panel, TableWrapper } from "../LabList/styled";

// Баллы из файла в таблицу курса (docs/SCORE_IMPORT_PLAN.md §9): файл или
// вставленный текст -> столбец -> предпросмотр -> запись -> отчёт.

const STATUS_ORDER = ["ok", "error", "occupied", "not_found", "ambiguous", "duplicate", "no_column", "invalid"];

async function api(url, options) {
  const response = await fetch(url, { credentials: "include", ...options });
  const data = await response.json().catch(() => null);
  if (!response.ok) {
    const error = new Error((data && (data.message || data.detail)) || `HTTP ${response.status}`);
    error.status = response.status;
    error.code = data && typeof data.detail === "string" ? data.detail : null;
    throw error;
  }
  return data;
}

export const ScoreImport = () => {
  const { courseId } = useParams();
  const navigate = useNavigate();
  const { t } = useTranslation();
  const base = `/api/v1/admin/courses/${encodeURIComponent(courseId)}`;

  const [columns, setColumns] = useState(null); // {columns: [{name, sheets}], sheets}
  const [source, setSource] = useState("file"); // file | text
  const [file, setFile] = useState(null);
  const [text, setText] = useState("");
  const [column, setColumn] = useState("");
  const [key, setKey] = useState(""); // "" = detect
  const [partial, setPartial] = useState(false);
  const [preview, setPreview] = useState(null);
  const [report, setReport] = useState(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState(null);
  const [snackbar, setSnackbar] = useState(null);

  const errorText = (err) =>
    err.status === 404
      ? t("adminAuth.courseNotFoundOrNoAccess")
      : err.code
        ? t(`scoreImport.errors.${err.code}`, { defaultValue: err.message })
        : err.message;

  useEffect(() => {
    api(`${base}/sheet-columns`)
      .then(setColumns)
      .catch((err) => setError(errorText(err)));
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [base]);

  // Any change of the input makes the preview stale.
  const reset = () => {
    setPreview(null);
    setReport(null);
    setError(null);
  };

  const appliedKey = preview ? preview.key : key;
  const partialAllowed = appliedKey !== "github";

  const check = async () => {
    setBusy(true);
    reset();
    const body = new FormData();
    if (source === "file") body.append("file", file);
    else body.append("text", text);
    body.append("column", column);
    body.append("key", key);
    if (partial && key !== "github") body.append("partial", "true");
    try {
      setPreview(await api(`${base}/score-import/preview`, { method: "POST", body }));
    } catch (err) {
      setError(errorText(err));
    } finally {
      setBusy(false);
    }
  };

  const apply = async () => {
    setBusy(true);
    setError(null);
    try {
      const data = await api(`${base}/score-import/apply`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          rows: preview.rows,
          column,
          key: preview.key,
          partial: partial && preview.key !== "github",
          file_name: source === "file" && file ? file.name : "",
        }),
      });
      setReport(data);
      setSnackbar({ severity: "success", message: t("scoreImport.written", { count: data.summary.ok }) });
    } catch (err) {
      setError(errorText(err));
    } finally {
      setBusy(false);
    }
  };

  const shown = report || preview;
  const groups = useMemo(() => {
    if (!shown) return [];
    return STATUS_ORDER.map((status) => ({
      status,
      rows: shown.results.filter((r) => r.status === status),
    })).filter((g) => g.rows.length > 0);
  }, [shown]);

  const note = (r) => {
    if (r.status === "occupied") return t("scoreImport.notes.current", { value: r.current });
    if (r.status === "ambiguous" && r.sheets) return t("scoreImport.notes.sheets", { sheets: r.sheets.join(", ") });
    if (r.status === "invalid") return t(`scoreImport.notes.${r.error}`, { defaultValue: r.error });
    return "";
  };

  const hasComments = !!shown && shown.results.some((r) => r.comment);

  const rowsTable = (rows) => (
    <TableWrapper>
      <Table size="small">
        <TableHead>
          <TableRow>
            <TableCell>{t("scoreImport.table.line")}</TableCell>
            <TableCell>{t("scoreImport.table.key")}</TableCell>
            <TableCell>{t("scoreImport.table.value")}</TableCell>
            <TableCell>{t("scoreImport.table.student")}</TableCell>
            <TableCell>{t("scoreImport.table.cell")}</TableCell>
            {hasComments && <TableCell>{t("scoreImport.table.comment")}</TableCell>}
            <TableCell>{t("scoreImport.table.note")}</TableCell>
          </TableRow>
        </TableHead>
        <TableBody>
          {rows.map((r) => (
            <TableRow key={r.line}>
              <TableCell>{r.line}</TableCell>
              <TableCell>{r.key}</TableCell>
              <TableCell>{r.display}</TableCell>
              <TableCell>
                {r.name}
                {r.login && <span style={{ color: "#777" }}> ({r.login})</span>}
              </TableCell>
              <TableCell style={{ whiteSpace: "nowrap" }}>{r.sheet && `${r.sheet}!${r.cell || ""}`}</TableCell>
              {hasComments && (
                <TableCell style={{ whiteSpace: "pre-line", minWidth: 240, fontSize: 13 }}>{r.comment || ""}</TableCell>
              )}
              <TableCell>{note(r)}</TableCell>
            </TableRow>
          ))}
        </TableBody>
      </Table>
    </TableWrapper>
  );

  const ready = column && (source === "file" ? !!file : text.trim() !== "");
  const sheetErrors = report ? Object.entries(report.sheets || {}).filter(([, s]) => s.error) : [];
  const commentErrors = report ? Object.entries(report.sheets || {}).filter(([, s]) => s.comment_error) : [];
  const commentsAdded = report ? Object.values(report.sheets || {}).reduce((n, s) => n + (s.comments || 0), 0) : 0;

  return (
    <Container>
      <Panel>
        <BackButton onClick={() => navigate("/admin/courses")}>{t("adminLabs.back")}</BackButton>
        <PageTitle>{t("scoreImport.title")}</PageTitle>
        <p style={{ color: "#555", marginTop: 0 }}>{t("scoreImport.intro")}</p>

        <Tabs
          value={source}
          onChange={(_, value) => {
            setSource(value);
            reset();
          }}
        >
          <Tab value="file" label={t("scoreImport.sourceFile")} />
          <Tab value="text" label={t("scoreImport.sourceText")} />
        </Tabs>

        <div style={{ display: "flex", flexDirection: "column", gap: 12, margin: "12px 0 24px" }}>
          {source === "file" ? (
            <div>
              <Button variant="outlined" component="label">
                {t("scoreImport.chooseFile")}
                <input
                  type="file"
                  accept=".xlsx,.csv,.txt"
                  hidden
                  onChange={(e) => {
                    setFile(e.target.files[0] || null);
                    e.target.value = "";
                    reset();
                  }}
                />
              </Button>{" "}
              {file ? <span>{file.name}</span> : <span style={{ color: "#777" }}>{t("scoreImport.fileHint")}</span>}
            </div>
          ) : (
            <TextField
              multiline
              minRows={6}
              placeholder={t("scoreImport.textHint")}
              value={text}
              onChange={(e) => {
                setText(e.target.value);
                reset();
              }}
            />
          )}

          <div style={{ display: "flex", flexWrap: "wrap", gap: 12 }}>
            <TextField
              select
              size="small"
              label={t("scoreImport.column")}
              value={column}
              onChange={(e) => {
                setColumn(e.target.value);
                reset();
              }}
              style={{ minWidth: 260 }}
              disabled={!columns}
            >
              {(columns ? columns.columns : []).map((c) => (
                <MenuItem key={c.name} value={c.name} disabled={c.sheets === 0}>
                  {c.name}
                  <span style={{ color: "#777", marginLeft: 8 }}>
                    {t("scoreImport.columnSheets", { count: c.sheets, total: columns.sheets })}
                  </span>
                </MenuItem>
              ))}
            </TextField>
            <TextField
              select
              size="small"
              label={t("scoreImport.key")}
              value={key}
              onChange={(e) => {
                setKey(e.target.value);
                reset();
              }}
              style={{ minWidth: 220 }}
            >
              <MenuItem value="">{t("scoreImport.keyAuto")}</MenuItem>
              <MenuItem value="name">{t("scoreImport.keyName")}</MenuItem>
              <MenuItem value="github">{t("scoreImport.keyGithub")}</MenuItem>
            </TextField>
          </div>
          <FormControlLabel
            control={
              <Checkbox
                checked={partial && partialAllowed}
                disabled={!partialAllowed}
                onChange={(e) => {
                  setPartial(e.target.checked);
                  reset();
                }}
              />
            }
            label={t("scoreImport.partial")}
          />
          <div style={{ color: "#777", fontSize: 13, marginTop: -12 }}>{t("scoreImport.partialHint")}</div>

          <div>
            <Button variant="outlined" onClick={check} disabled={!ready || busy}>
              {t("scoreImport.check")}
            </Button>
          </div>
          {error && <Alert severity="error">{error}</Alert>}
        </div>

        {shown && (
          <>
            {preview && (
              <Alert severity="info" style={{ marginBottom: 12 }}>
                {t(preview.key === "github" ? "scoreImport.matchedByGithub" : "scoreImport.matchedByName")}
                {!key && ` ${t("scoreImport.detected")}`}
              </Alert>
            )}
            {shown.sheets_without_column.length > 0 && (
              <Alert severity="warning" style={{ marginBottom: 12 }}>
                {t("scoreImport.sheetsWithoutColumn", { sheets: shown.sheets_without_column.join(", ") })}
              </Alert>
            )}
            {shown.sheets_without_github.length > 0 && (
              <Alert severity="warning" style={{ marginBottom: 12 }}>
                {t("scoreImport.sheetsWithoutGithub", { sheets: shown.sheets_without_github.join(", ") })}
              </Alert>
            )}
            {sheetErrors.map(([title, s]) => (
              <Alert key={title} severity="error" style={{ marginBottom: 12 }}>
                {t("scoreImport.sheetError", { sheet: title, error: s.error })}
              </Alert>
            ))}
            {commentErrors.map(([title, s]) => (
              <Alert key={`c-${title}`} severity="warning" style={{ marginBottom: 12 }}>
                {t("scoreImport.commentError", { sheet: title, error: s.comment_error })}
              </Alert>
            ))}
            {commentsAdded > 0 && (
              <Alert severity="success" style={{ marginBottom: 12 }}>
                {t("scoreImport.comments", { count: commentsAdded })}
              </Alert>
            )}

            {groups.map((g) => (
              <details key={g.status} open={g.status === "ok"} style={{ marginBottom: 16 }}>
                <summary style={{ cursor: "pointer", fontWeight: 600, margin: "8px 0" }}>
                  {t(`scoreImport.status.${report && g.status === "ok" ? "written" : g.status}`)} ({g.rows.length})
                </summary>
                {rowsTable(g.rows)}
              </details>
            ))}

            {!report && (
              <Button variant="contained" onClick={apply} disabled={busy || preview.summary.ok === 0}>
                {t("scoreImport.apply", { count: preview.summary.ok })}
              </Button>
            )}
          </>
        )}

        <Snackbar open={!!snackbar} autoHideDuration={5000} onClose={() => setSnackbar(null)}>
          {snackbar ? <Alert severity={snackbar.severity}>{snackbar.message}</Alert> : undefined}
        </Snackbar>
      </Panel>
    </Container>
  );
};
