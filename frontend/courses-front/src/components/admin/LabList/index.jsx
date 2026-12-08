import { useState, useEffect, useRef, useCallback } from "react";
import { useTranslation } from "react-i18next";
import {
  Table,
  TableHead,
  TableBody,
  TableRow,
  TableCell,
  Tooltip,
  Chip,
  LinearProgress,
  Snackbar,
  Alert,
  Dialog,
  DialogTitle,
  DialogContent,
  DialogActions,
  Button as MuiButton,
  Checkbox,
  IconButton,
} from "@mui/material";
import { BulkGradeDialog } from "./BulkGradeDialog";

// Иконка копирования (два листа) - та же, что на GitHub: Octicons copy-16,
// встроенная, чтобы не тащить @mui/icons-material ради одного значка.
// currentColor - цвет наследуется от кнопки, поэтому тема не ломается.
function CopyIcon() {
  return (
    <svg viewBox="0 0 16 16" width="16" height="16" fill="currentColor" aria-hidden="true" focusable="false">
      <path d="M0 6.75C0 5.784.784 5 1.75 5h1.5a.75.75 0 0 1 0 1.5h-1.5a.25.25 0 0 0-.25.25v7.5c0 .138.112.25.25.25h7.5a.25.25 0 0 0 .25-.25v-1.5a.75.75 0 0 1 1.5 0v1.5A1.75 1.75 0 0 1 9.25 16h-7.5A1.75 1.75 0 0 1 0 14.25Z" />
      <path d="M5 1.75C5 .784 5.784 0 6.75 0h7.5C15.216 0 16 .784 16 1.75v7.5A1.75 1.75 0 0 1 14.25 11h-7.5A1.75 1.75 0 0 1 5 9.25Zm1.75-.25a.25.25 0 0 0-.25.25v7.5c0 .138.112.25.25.25h7.5a.25.25 0 0 0 .25-.25v-7.5a.25.25 0 0 0-.25-.25Z" />
    </svg>
  );
}
import {
  Container,
  Panel,
  PageTitle,
  BackButton,
  TableWrapper,
  SelectableTableWrapper,
  HintText,
  JoinLinkCell,
  JoinLinkLine,
  JoinLinkText,
} from "./styled";

// Опрос статуса фоновой работы - см. main.py GET /admin/propagate-jobs/{job_id}
const JOB_POLL_INTERVAL_MS = 2000;

// Состояние окна доступности лабы (main.py `join_state`,
// docs/SECRET_JOIN_LINKS_PLAN.md §9.1).
const JOIN_STATE_COLOR = {
  not_open: "default",
  open: "success",
  closed: "warning",
};

const RESULT_STATUS_COLOR = {
  needs_update: "primary",
  pr_created: "success",
  pr_updated: "success",
  up_to_date: "info",
  pr_exists: "info",
  not_a_fork: "warning",
  error: "error",
};

// Порядок групп в предпросмотре: сначала строки, которые можно выбрать для
// рассылки, затем те, где делать нечего, и в конце - требующие внимания.
const PREVIEW_STATUS_ORDER = ["needs_update", "pr_exists", "up_to_date", "error", "not_a_fork"];

const byRepoName = (a, b) => a.repo.localeCompare(b.repo, undefined, { sensitivity: "base" });

const previewRank = (r) => {
  const index = PREVIEW_STATUS_ORDER.indexOf(r.status);
  return index === -1 ? PREVIEW_STATUS_ORDER.length : index;
};

async function fetchJson(url, options) {
  const response = await fetch(url, { credentials: "include", ...options });
  let data = null;
  try {
    data = await response.json();
  } catch {
    // no body
  }
  if (!response.ok) {
    const error = new Error((data && data.detail) || `HTTP ${response.status}`);
    error.status = response.status;
    throw error;
  }
  return data;
}

export const LabList = ({ courseId, onBack }) => {
  const { t } = useTranslation();

  const [labs, setLabs] = useState([]);
  // Название курса для заголовка страницы. Админский список лаб его не
  // отдаёт (это плоский список работ), поэтому берём из публичной карточки
  // курса; до её загрузки заголовок остаётся без названия.
  const [courseName, setCourseName] = useState(null);
  const [loading, setLoading] = useState(true);
  const [snackbar, setSnackbar] = useState({ open: false, message: "", severity: "info" });

  const [selectedLab, setSelectedLab] = useState(null);
  const [dryRunOpen, setDryRunOpen] = useState(false);
  const [dryRunLoading, setDryRunLoading] = useState(false);
  const [dryRunResult, setDryRunResult] = useState(null);
  // Имена репозиториев, которым уйдёт обновление. Заполняется всеми
  // needs_update при получении предпросмотра; выбор живёт только пока
  // открыт диалог - при повторном открытии список перезапрашивается.
  const [selectedRepos, setSelectedRepos] = useState([]);
  const [starting, setStarting] = useState(false);

  const [job, setJob] = useState(null);
  const pollRef = useRef(null);

  // Лаба, для которой открыт диалог массовой проверки (независим от рассылки)
  const [bulkLab, setBulkLab] = useState(null);

  const showSnackbar = (message, severity = "info") => setSnackbar({ open: true, message, severity });

  // Ссылку нельзя собрать руками - её можно только скопировать отсюда.
  const copyJoinLink = (link) => {
    const done = () => showSnackbar(t("adminLabs.join.copied"), "success");
    if (navigator.clipboard && navigator.clipboard.writeText) {
      navigator.clipboard.writeText(link).then(done, () => window.prompt(t("adminLabs.join.copyPrompt"), link));
      return;
    }
    window.prompt(t("adminLabs.join.copyPrompt"), link);
  };

  const formatMoment = (iso) => {
    if (!iso) return null;
    const date = new Date(iso);
    return Number.isNaN(date.getTime()) ? null : date.toLocaleString();
  };

  const joinStateLabel = (lab) => {
    if (lab.join_state === "not_open") {
      const moment = formatMoment(lab.opens_at);
      return moment ? t("adminLabs.join.opensAt", { moment }) : t("adminLabs.join.notScheduled");
    }
    if (lab.join_state === "closed") {
      const moment = formatMoment(lab.closes_at);
      return moment ? t("adminLabs.join.closedAt", { moment }) : t("adminLabs.join.closed");
    }
    const moment = formatMoment(lab.closes_at);
    return moment ? t("adminLabs.join.openUntil", { moment }) : t("adminLabs.join.open");
  };

  const loadLabs = useCallback(() => {
    setLoading(true);
    fetchJson(`/api/v1/admin/courses/${courseId}/labs`)
      .then((data) => {
        setLabs(data);
        setLoading(false);
      })
      .catch((err) => {
        setLoading(false);
        showSnackbar(
          err.status === 404
            ? t("adminAuth.courseNotFoundOrNoAccess")
            : err.message || t("adminLabs.errorLoadingLabs"),
          "error"
        );
      });
  }, [courseId, t]);

  useEffect(() => {
    loadLabs();
  }, [loadLabs]);

  useEffect(() => {
    let current = true;
    fetchJson(`/api/v1/courses/${courseId}`)
      .then((data) => {
        if (current) setCourseName(data && data.name ? data.name : null);
      })
      .catch(() => {
        // Название - украшение заголовка: без него страница полностью
        // работоспособна, поэтому ошибку не показываем.
        if (current) setCourseName(null);
      });
    return () => {
      current = false;
    };
  }, [courseId]);

  const stopPolling = () => {
    if (pollRef.current) {
      clearInterval(pollRef.current);
      pollRef.current = null;
    }
  };

  useEffect(() => stopPolling, []);

  const pollJob = useCallback((jobId) => {
    stopPolling();
    const poll = () => {
      fetchJson(`/api/v1/admin/propagate-jobs/${jobId}`)
        .then((data) => {
          setJob(data);
          if (data.status !== "running") {
            stopPolling();
          }
        })
        .catch(() => {
          stopPolling();
        });
    };
    poll();
    pollRef.current = setInterval(poll, JOB_POLL_INTERVAL_MS);
  }, []);

  const handleUpdateClick = (lab) => {
    setSelectedLab(lab);
    setDryRunResult(null);
    setDryRunOpen(true);
    setDryRunLoading(true);
    fetchJson(`/api/v1/admin/courses/${courseId}/labs/${lab.id}/propagate-template-update`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ dry_run: true }),
    })
      .then((data) => {
        setDryRunResult(data);
        setSelectedRepos(
          data.results.filter((r) => r.status === "needs_update").map((r) => r.repo)
        );
        setDryRunLoading(false);
      })
      .catch((err) => {
        setDryRunLoading(false);
        setDryRunOpen(false);
        showSnackbar(err.message || t("adminLabs.errors.dryRunFailed"), "error");
      });
  };

  const handleCloseDryRun = () => {
    setDryRunOpen(false);
    setSelectedLab(null);
    setDryRunResult(null);
    setSelectedRepos([]);
  };

  const toggleRepo = (repo) =>
    setSelectedRepos((current) =>
      current.includes(repo) ? current.filter((r) => r !== repo) : [...current, repo]
    );

  const handleConfirmRun = () => {
    if (!selectedLab) return;
    setStarting(true);
    fetchJson(`/api/v1/admin/courses/${courseId}/labs/${selectedLab.id}/propagate-template-update`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ dry_run: false, repos: selectedRepos }),
    })
      .then((data) => {
        setStarting(false);
        setDryRunOpen(false);
        setJob({
          job_id: data.job_id,
          status: "running",
          total: selectedRepos.length,
          processed: 0,
          results: [],
        });
        pollJob(data.job_id);
      })
      .catch((err) => {
        setStarting(false);
        if (err.status === 409) {
          showSnackbar(t("adminLabs.errors.alreadyRunning"), "error");
        } else {
          showSnackbar(err.message || t("adminLabs.errors.startFailed"), "error");
        }
      });
  };

  const handleCloseJob = () => {
    stopPolling();
    setJob(null);
    setSelectedLab(null);
  };

  const previewRows = dryRunResult
    ? [...dryRunResult.results].sort((a, b) => previewRank(a) - previewRank(b) || byRepoName(a, b))
    : [];
  const countByStatus = (status) => previewRows.filter((r) => r.status === status).length;
  const willProcess = previewRows.filter((r) => r.status === "needs_update");
  // Статус строки; текст ошибки показывается целиком - по нему преподаватель
  // понимает, что чинить (например, права токена). Ссылка на PR - только в
  // предпросмотре: в таблице итогов для неё есть отдельная колонка.
  const renderStatus = (r, label, withPrLink = false) => (
    <>
      <Chip size="small" color={RESULT_STATUS_COLOR[r.status] || "default"} label={label} />
      {r.status === "error" && r.message && <HintText>{r.message}</HintText>}
      {/* Коммитов шаблона нет, а изменения есть - PR влили через squash/rebase */}
      {r.status === "up_to_date" && r.commits_behind > 0 && (
        <HintText>{t("adminLabs.progress.appliedWithOtherCommits")}</HintText>
      )}
      {withPrLink && r.pr_url && (
        <HintText>
          <a href={r.pr_url} target="_blank" rel="noopener noreferrer" onClick={(e) => e.stopPropagation()}>
            {t("adminLabs.progress.openPr")}
          </a>
        </HintText>
      )}
    </>
  );

  const allSelected = willProcess.length > 0 && selectedRepos.length === willProcess.length;
  const someSelected = selectedRepos.length > 0 && !allSelected;
  const toggleAll = () =>
    setSelectedRepos(allSelected ? [] : willProcess.map((r) => r.repo));

  return (
    <Container>
      <Panel>
        <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", gap: 8 }}>
          <BackButton onClick={onBack}>{t("adminLabs.back")}</BackButton>
          <div style={{ display: "flex", gap: 8, flexWrap: "wrap", justifyContent: "flex-end" }}>
            <MuiButton variant="outlined" href={`/admin/courses/${encodeURIComponent(courseId)}/score-import`}>
              {t("scoreImport.link")}
            </MuiButton>
            <MuiButton variant="outlined" href={`/admin/courses/${encodeURIComponent(courseId)}/quizzes`}>
              {t("quizAdmin.title")}
            </MuiButton>
          </div>
        </div>
        <PageTitle>
          {courseName
            ? t("adminLabs.titleWithCourse", { course: courseName })
            : t("adminLabs.title")}
        </PageTitle>

        {loading ? (
          <HintText>{t("adminLabs.loading")}</HintText>
        ) : (
          <TableWrapper>
            <Table size="small">
              <TableHead>
                <TableRow>
                  <TableCell>{t("adminLabs.columns.number")}</TableCell>
                  <TableCell>{t("adminLabs.columns.shortName")}</TableCell>
                  <TableCell>{t("adminLabs.columns.githubPrefix")}</TableCell>
                  <TableCell>{t("adminLabs.columns.templateRepo")}</TableCell>
                  <TableCell>{t("adminLabs.columns.provisioning")}</TableCell>
                  <TableCell>{t("adminLabs.columns.joinLink")}</TableCell>
                  <TableCell>{t("adminLabs.columns.actions")}</TableCell>
                </TableRow>
              </TableHead>
              <TableBody>
                {labs.map((lab) => (
                  <TableRow key={lab.id}>
                    <TableCell>{lab.id}</TableCell>
                    <TableCell>{lab.short_name}</TableCell>
                    <TableCell>{lab.github_prefix || "—"}</TableCell>
                    <TableCell>{lab.template_repo || "—"}</TableCell>
                    <TableCell>
                      {lab.repo_provisioning === "fork"
                        ? t("adminLabs.provisioningFork")
                        : t("adminLabs.provisioningTemplate")}
                    </TableCell>
                    <TableCell>
                      {lab.join_error ? (
                        <Chip size="small" color="error" label={lab.join_error} />
                      ) : lab.join_link ? (
                        <JoinLinkCell>
                          <JoinLinkLine>
                            <JoinLinkText title={lab.join_link}>{lab.join_link}</JoinLinkText>
                            <Tooltip title={t("adminLabs.join.copy")}>
                              <IconButton
                                size="small"
                                aria-label={t("adminLabs.join.copy")}
                                onClick={() => copyJoinLink(lab.join_link)}
                              >
                                <CopyIcon />
                              </IconButton>
                            </Tooltip>
                          </JoinLinkLine>
                          {(lab.join_secret || lab.opens_at || lab.closes_at) && (
                            <div>
                              <Chip
                                size="small"
                                color={JOIN_STATE_COLOR[lab.join_state] || "default"}
                                label={joinStateLabel(lab)}
                              />
                            </div>
                          )}
                          {lab.join_secret && <HintText>{t("adminLabs.join.revokeHint")}</HintText>}
                        </JoinLinkCell>
                      ) : lab.join_state && lab.join_state !== "open" ? (
                        <Chip
                          size="small"
                          color={JOIN_STATE_COLOR[lab.join_state] || "default"}
                          label={joinStateLabel(lab)}
                        />
                      ) : (
                        "—"
                      )}
                    </TableCell>
                    <TableCell>
                      {lab.can_propagate ? (
                        <MuiButton size="small" variant="outlined" onClick={() => handleUpdateClick(lab)}>
                          {t("adminLabs.updateButton")}
                        </MuiButton>
                      ) : (
                        <Tooltip title={t("adminLabs.disabledReason")}>
                          <span>
                            <MuiButton size="small" variant="outlined" disabled>
                              {t("adminLabs.updateButton")}
                            </MuiButton>
                          </span>
                        </Tooltip>
                      )}
                      <MuiButton
                        size="small"
                        variant="outlined"
                        sx={{ ml: 1 }}
                        onClick={() => setBulkLab(lab)}
                      >
                        {t("adminLabs.bulk.button")}
                      </MuiButton>
                    </TableCell>
                  </TableRow>
                ))}
              </TableBody>
            </Table>
          </TableWrapper>
        )}
      </Panel>

      {/* Диалог предпросмотра (dry-run) перед реальной рассылкой */}
      <Dialog open={dryRunOpen} onClose={handleCloseDryRun} maxWidth="sm" fullWidth>
        <DialogTitle>{t("adminLabs.dryRun.title")}</DialogTitle>
        <DialogContent>
          {dryRunLoading ? (
            <LinearProgress />
          ) : dryRunResult ? (
            <>
              <p>{t("adminLabs.dryRun.summary", { count: willProcess.length })}</p>
              <p>{t("adminLabs.dryRun.selectedCount", { selected: selectedRepos.length, total: willProcess.length })}</p>
              {["pr_exists", "up_to_date", "error", "not_a_fork"].map((status) => {
                const count = countByStatus(status);
                return count > 0 ? (
                  <p key={status}>{t(`adminLabs.dryRun.counts.${status}`, { count })}</p>
                ) : null;
              })}
              <SelectableTableWrapper>
                <Table size="small" stickyHeader>
                  <TableHead>
                    <TableRow>
                      <TableCell padding="checkbox">
                        <Checkbox
                          size="small"
                          checked={allSelected}
                          indeterminate={someSelected}
                          onChange={toggleAll}
                          disabled={willProcess.length === 0}
                          inputProps={{ "aria-label": t("adminLabs.dryRun.selectAll") }}
                        />
                      </TableCell>
                      <TableCell>{t("adminLabs.dryRun.selectAll")}</TableCell>
                      <TableCell />
                    </TableRow>
                  </TableHead>
                  <TableBody>
                    {previewRows.map((r) => {
                      // Выбрать можно только то, чему обновление действительно
                      // нужно; остальные строки объясняют, почему их не трогают.
                      const selectable = r.status === "needs_update";
                      return (
                        <TableRow
                          key={r.repo}
                          hover={selectable}
                          onClick={selectable ? () => toggleRepo(r.repo) : undefined}
                        >
                          <TableCell padding="checkbox">
                            {selectable && (
                              <Checkbox
                                size="small"
                                checked={selectedRepos.includes(r.repo)}
                                inputProps={{ "aria-label": r.repo }}
                              />
                            )}
                          </TableCell>
                          <TableCell>{r.repo}</TableCell>
                          <TableCell>
                            {renderStatus(
                              r,
                              t(`adminLabs.dryRun.statuses.${r.status}`, {
                                count: r.commits_behind,
                                defaultValue: r.status,
                              }),
                              true
                            )}
                          </TableCell>
                        </TableRow>
                      );
                    })}
                  </TableBody>
                </Table>
              </SelectableTableWrapper>
            </>
          ) : null}
        </DialogContent>
        <DialogActions>
          <MuiButton onClick={handleCloseDryRun}>{t("adminLabs.dryRun.cancel")}</MuiButton>
          <MuiButton
            variant="contained"
            disabled={dryRunLoading || starting || selectedRepos.length === 0}
            onClick={handleConfirmRun}
          >
            {t("adminLabs.dryRun.confirm", { count: selectedRepos.length })}
          </MuiButton>
        </DialogActions>
      </Dialog>

      {/* Прогресс и итоги фоновой рассылки */}
      <Dialog open={!!job} onClose={job && job.status !== "running" ? handleCloseJob : undefined} maxWidth="sm" fullWidth>
        <DialogTitle>{t("adminLabs.progress.title")}</DialogTitle>
        <DialogContent>
          {job && (
            <>
              <p>
                {job.status === "running" && t("adminLabs.progress.inProgress", { processed: job.processed, total: job.total })}
                {job.status === "done" && t("adminLabs.progress.done")}
                {job.status === "failed" && `${t("adminLabs.progress.failed")}${job.error ? `: ${job.error}` : ""}`}
              </p>
              {job.status === "running" && (
                <LinearProgress
                  variant={job.total ? "determinate" : "indeterminate"}
                  value={job.total ? (job.processed / job.total) * 100 : 0}
                />
              )}
              {job.results && job.results.length > 0 && (
                <TableWrapper>
                  <Table size="small">
                    <TableHead>
                      <TableRow>
                        <TableCell>{t("adminLabs.progress.columns.repo")}</TableCell>
                        <TableCell>{t("adminLabs.progress.columns.status")}</TableCell>
                        <TableCell>{t("adminLabs.progress.columns.link")}</TableCell>
                      </TableRow>
                    </TableHead>
                    <TableBody>
                      {[...job.results].sort(byRepoName).map((r) => (
                        <TableRow key={r.repo}>
                          <TableCell>{r.repo}</TableCell>
                          <TableCell>
                            {renderStatus(r, t(`adminLabs.progress.statuses.${r.status}`, r.status))}
                          </TableCell>
                          <TableCell>
                            {r.pr_url && (
                              <a href={r.pr_url} target="_blank" rel="noopener noreferrer">
                                {t("adminLabs.progress.openPr")}
                              </a>
                            )}
                          </TableCell>
                        </TableRow>
                      ))}
                    </TableBody>
                  </Table>
                </TableWrapper>
              )}
            </>
          )}
        </DialogContent>
        <DialogActions>
          <MuiButton onClick={handleCloseJob} disabled={job && job.status === "running"}>
            {t("adminLabs.progress.close")}
          </MuiButton>
        </DialogActions>
      </Dialog>

      {bulkLab && (
        <BulkGradeDialog
          courseId={courseId}
          lab={bulkLab}
          onClose={() => setBulkLab(null)}
          onError={(message) => showSnackbar(message, "error")}
        />
      )}

      <Snackbar
        open={snackbar.open}
        autoHideDuration={6000}
        onClose={() => setSnackbar((prev) => ({ ...prev, open: false }))}
        anchorOrigin={{ vertical: "bottom", horizontal: "center" }}
      >
        <Alert
          onClose={() => setSnackbar((prev) => ({ ...prev, open: false }))}
          severity={snackbar.severity}
          sx={{ width: "100%" }}
        >
          {snackbar.message}
        </Alert>
      </Snackbar>
    </Container>
  );
};
