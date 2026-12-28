import { useState, useEffect, useRef } from "react";
import { useNavigate } from "react-router-dom";
import CodeMirror from "@uiw/react-codemirror";
import { yaml } from "@codemirror/lang-yaml";
import { Select, MenuItem, TextField } from "@mui/material";
import { useTranslation } from "react-i18next";
import {
  Button,
  ButtonGroup,
  CourseCardContainer,
  CourseTitle,
  Description,
  Details,
  DetailsContainer,
  HeaderCard,
  ImageBlock,
  InfoTitle,
  MainContainer,
  SelectButton,
  SemesterTitle,
  Title,
  FixedAdminButton,
  StatusSwitcher,
} from "./styled";
import { fetchAdminCourses, fetchCourseDetails, fetchCourses } from "../../api";
import { CourseHistoryDialog } from "../course-history";
import { colors } from "../../../theme";
import {
  Snackbar,
  Alert,
  Dialog,
  DialogTitle,
  DialogContent,
  DialogActions,
} from "@mui/material";

export const CourseList = ({ onSelectCourse, isAdmin = false }) => {
  const { t, i18n } = useTranslation();
  const navigate = useNavigate();

  const [courses, setCourses] = useState([]);
  const [courseStatus, setCourseStatus] = useState("active"); // "active", "archived", "all"
  const [expandedCourse, setExpandedCourse] = useState(null);
  const [editingCourseId, setEditingCourseId] = useState(null);
  const [editContent, setEditContent] = useState("");
  const [originalContent, setOriginalContent] = useState("");
  // Версия файла, загруженная в редактор: уходит в PUT, чтобы чужая правка,
  // сохранённая за это время, дала 409, а не была молча затёрта.
  const [editVersion, setEditVersion] = useState(null);
  const [conflictMessage, setConflictMessage] = useState(null);
  // Необязательное описание правки - становится сообщением коммита в
  // репозитории конфигураций вместо безликого «правка через админку».
  const [commitMessage, setCommitMessage] = useState("");
  const [historyCourseId, setHistoryCourseId] = useState(null);
  const [isFullscreen, setIsFullscreen] = useState(false);
  const [snackbar, setSnackbar] = useState({
    open: false,
    message: "",
    severity: "info",
  });
  const [openConfirmDialog, setOpenConfirmDialog] = useState(false);
  const [selectedCourseId, setSelectedCourseId] = useState(null);

  const fileInputRef = useRef();

  const showSnackbar = (message, severity = "info") => {
    setSnackbar({ open: true, message, severity });
  };

  // Админка берёт только доступные вошедшему курсы, публичная страница - все.
  const loadCourses = (status) => (isAdmin ? fetchAdminCourses(status) : fetchCourses(status));

  // 404 на маршрутах курса в админке - и несуществующий, и чужой курс.
  const errorDetail = (response, data, fallbackKey) =>
    response.status === 404
      ? t("adminAuth.courseNotFoundOrNoAccess")
      : (data && data.detail) || t(fallbackKey);

  const handleCloseSnackbar = () => {
    setSnackbar((prev) => ({ ...prev, open: false }));
  };

  useEffect(() => {
    loadCourses(courseStatus)
      .then(setCourses)
      .catch(() => showSnackbar(t("errorLoadingCourses"), "error"));
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [t, courseStatus, isAdmin]);

  const handleDeleteConfirmation = (courseId) => {
    setSelectedCourseId(courseId);
    setOpenConfirmDialog(true);
  };

  const handleConfirmDelete = async () => {
    try {
      const response = await fetch(`/api/v1/courses/${selectedCourseId}`, {
        method: "DELETE",
        credentials: "include",
      });

      if (response.ok) {
        showSnackbar(t("courseDeleted"), "success");
        loadCourses(courseStatus).then(setCourses);
      } else {
        const data = await response.json().catch(() => null);
        showSnackbar(errorDetail(response, data, "errorDeletingCourse"), "error");
      }
    } catch (error) {
      console.error(error);
      showSnackbar(t("errorDeletingCourse"), "error");
    } finally {
      setOpenConfirmDialog(false);
    }
  };

  const handleExpand = async (courseId) => {
    if (expandedCourse === courseId) {
      setExpandedCourse(null);
      return;
    }

    try {
      const details = await fetchCourseDetails(courseId);
      setCourses((prev) =>
        prev.map((course) =>
          course.id === courseId ? { ...course, details } : course
        )
      );
      setExpandedCourse(courseId);
    } catch (error) {
      console.error(error);
      showSnackbar(error.message || t("errorLoadingCourseDetails"), "error");
    }
  };

  const handleCancelDelete = () => {
    setOpenConfirmDialog(false);
  };

  const handleEdit = async (courseId) => {
    try {
      const response = await fetch(`/api/v1/courses/${courseId}/edit`, {
        credentials: "include",
      });
      if (!response.ok) {
        throw new Error(
          response.status === 404
            ? t("adminAuth.courseNotFoundOrNoAccess")
            : t("errorLoadingCourseForEdit")
        );
      }
      const data = await response.json();
      setEditingCourseId(courseId);
      setEditContent(data.content);
      setOriginalContent(data.content);
      setEditVersion(data.version);
      setCommitMessage("");
    } catch (error) {
      console.error(error);
      showSnackbar(error.message || t("errorLoadingCourseForEdit"), "error");
    }
  };

  const handleSave = async () => {
    try {
      const response = await fetch(`/api/v1/courses/${editingCourseId}/edit`, {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        credentials: "include",
        body: JSON.stringify({
          content: editContent,
          version: editVersion,
          message: commitMessage.trim() || null,
        }),
      });

      if (response.ok) {
        showSnackbar(t("changesSaved"), "success");
        setEditingCourseId(null);
        setIsFullscreen(false);
        loadCourses(courseStatus).then(setCourses);
      } else {
        // Правки остаются в редакторе при любой ошибке - их можно скопировать.
        const data = await response.json().catch(() => null);
        if (response.status === 409) {
          setConflictMessage((data && data.detail) || t("courseStore.conflict"));
        } else if (response.status === 503) {
          showSnackbar(t("courseStore.unavailable"), "error");
        } else {
          showSnackbar(errorDetail(response, data, "errorSavingCourse"), "error");
        }
      }
    } catch (error) {
      console.error(error);
      showSnackbar(t("errorSavingCourse"), "error");
    }
  };

  // Заменить содержимое редактора актуальной версией из хранилища (после 409).
  const handleReloadLatest = async () => {
    const courseId = editingCourseId;
    setConflictMessage(null);
    await handleEdit(courseId);
  };

  const handleCancel = () => {
    setEditContent(originalContent);
    setEditingCourseId(null);
    setIsFullscreen(false);
  };

  const handleUploadClick = () => {
    fileInputRef.current?.click();
  };

  const handleFileChange = async (e) => {
    const file = e.target.files[0];
    if (!file) return;

    const formData = new FormData();
    formData.append("file", file);

    try {
      const response = await fetch("/api/v1/courses/upload", {
        method: "POST",
        credentials: "include",
        body: formData,
      });

      if (response.ok) {
        showSnackbar(t("courseUploaded"), "success");
        loadCourses(courseStatus).then(setCourses);
      } else {
        const data = await response.json();
        showSnackbar(data.detail || t("errorUploadingCourse"), "error");
      }
    } catch (error) {
      console.error(error);
      showSnackbar(t("errorUploadingFile"), "error");
    }
  };


  const languages = [
    { code: "ru", label: "Русский" },
    { code: "en", label: "English" },
    { code: "zh", label: "中文" },
  ];

  return (
    <MainContainer style={{ position: "relative" }}>
      {/* Выпадающий список выбора языка */}
      <Select
        value={i18n.language}
        onChange={(e) => i18n.changeLanguage(e.target.value)}
        style={{
          position: "fixed",
          top: 16,
          right: 16,
          zIndex: 3200,
          minWidth: 120,
          backgroundColor: "#555",
          color: "#fff",
        }}
        variant="outlined"
        size="small"
        sx={{
          ".MuiOutlinedInput-notchedOutline": { borderColor: "#555" },
          "&.Mui-focused .MuiOutlinedInput-notchedOutline": {
            borderColor: "#888",
          },
          ".MuiSvgIcon-root": { color: "#fff" },
        }}
        MenuProps={{
          disablePortal: true,
          sx: {
            zIndex: 3200,
          },
          PaperProps: {
            sx: {
              zIndex: 3200,
            },
          },
        }}
      >
        {languages.map(({ code, label }) => (
          <MenuItem key={code} value={code}>
            {label}
          </MenuItem>
        ))}
      </Select>

      {/* Переключатель статусов курсов - компактный, в углу */}
      <StatusSwitcher $clearPinned={isAdmin}>
        <Button
          onClick={() => setCourseStatus("active")}
          style={{
            backgroundColor: courseStatus === "active" ? "#3c3c43" : "#f5f5f5",
            color: courseStatus === "active" ? "#fff" : "#666",
            border: `1px solid ${courseStatus === "active" ? "#3c3c43" : "#ddd"}`,
            padding: "6px 10px",
            fontSize: "12px",
            minWidth: "auto",
            width: "100%",
          }}
        >
          {t("activeCourses")}
        </Button>
        <Button
          onClick={() => setCourseStatus("archived")}
          style={{
            backgroundColor: courseStatus === "archived" ? "#3c3c43" : "#f5f5f5",
            color: courseStatus === "archived" ? "#fff" : "#666",
            border: `1px solid ${courseStatus === "archived" ? "#3c3c43" : "#ddd"}`,
            padding: "6px 10px",
            fontSize: "12px",
            minWidth: "auto",
            width: "100%",
          }}
        >
          {t("archivedCourses")}
        </Button>
        {isAdmin && (
          <Button
            onClick={() => setCourseStatus("all")}
            style={{
              backgroundColor: courseStatus === "all" ? "#3c3c43" : "#f5f5f5",
              color: courseStatus === "all" ? "#fff" : "#666",
              border: `1px solid ${courseStatus === "all" ? "#3c3c43" : "#ddd"}`,
              padding: "6px 10px",
              fontSize: "12px",
              minWidth: "auto",
              width: "100%",
            }}
          >
            {t("allCourses")}
          </Button>
        )}
      </StatusSwitcher>

      {isAdmin && (
        <>
          <FixedAdminButton onClick={handleUploadClick}>
            {t("loadCourse")}
          </FixedAdminButton>
          <input
            type="file"
            accept=".yaml,.yml"
            ref={fileInputRef}
            style={{ display: "none" }}
            onChange={handleFileChange}
          />
        </>
      )}

      {courses.map((course) => (
        <CourseCardContainer key={course.id}>
          <HeaderCard>
            <CourseTitle>{course.name}</CourseTitle>
            {course.university && (
              <SemesterTitle style={{ marginBottom: "4px" }}>
                {course.university}
              </SemesterTitle>
            )}
            <SemesterTitle>
              {t("semester")}: {course.semester}
            </SemesterTitle>
          </HeaderCard>
          <ImageBlock $logo={course.logo} />

          {expandedCourse === course.id && course.details && (
            <DetailsContainer>
              <InfoTitle>{t("information")}</InfoTitle>

              <Details>
                <Title>{t("email")}:</Title>
                <Description>{course.details.email}</Description>
              </Details>

              <Details>
                <Title>{t("githubOrganization")}:</Title>
                <Description>
                  {course.details["github-organization"] ? (
                    <a
                      href={`https://github.com/${course.details["github-organization"]}`}
                      target="_blank"
                      rel="noopener noreferrer"
                      style={{ color: "#1976d2", textDecoration: "underline" }}
                    >
                      {course.details["github-organization"]}
                    </a>
                  ) : (
                    "—"
                  )}
                </Description>
              </Details>

              {/* Google Spreadsheet link hidden per user request */}
              {/* <Details>
                <Title>{t("googleSpreadsheet")}:</Title>
                <Description>
                  {course.details["google-spreadsheet"] ? (
                    <a
                      href={`https://docs.google.com/spreadsheets/d/${course.details["google-spreadsheet"]}`}
                      target="_blank"
                      rel="noopener noreferrer"
                      style={{ color: "#1976d2", textDecoration: "underline" }}
                    >
                      {course.details["google-spreadsheet"]}
                    </a>
                  ) : (
                    "—"
                  )}
                </Description>
              </Details> */}
            </DetailsContainer>
          )}

          {editingCourseId === course.id ? (
            <div style={{ marginTop: "10px", position: "relative" }}>
              <CodeMirror
                value={editContent}
                onChange={setEditContent}
                extensions={[yaml()]}
                height={isFullscreen ? "80vh" : "300px"}
                style={{
                  width: isFullscreen ? "95vw" : "100%",
                  position: isFullscreen ? "fixed" : "static",
                  top: isFullscreen ? "50%" : "auto",
                  left: isFullscreen ? "50%" : "auto",
                  transform: isFullscreen ? "translate(-50%, -50%)" : "none",
                  zIndex: isFullscreen ? 2000 : "auto",
                  backgroundColor: "#fff",
                  borderRadius: "8px",
                  border: "1px solid #ddd",
                  fontSize: "14px",
                }}
              />

              <ButtonGroup
                style={{
                  justifyContent: "center",
                  gap: "12px",
                  marginTop: "8px",
                  flexWrap: "wrap",
                  position: isFullscreen ? "fixed" : "static",
                  bottom: isFullscreen ? "20px" : "auto",
                  left: isFullscreen ? "50%" : "auto",
                  transform: isFullscreen ? "translateX(-50%)" : "none",
                  width: isFullscreen ? "95vw" : "auto",
                  zIndex: 2100,
                }}
              >
                <TextField
                  size="small"
                  value={commitMessage}
                  onChange={(e) => setCommitMessage(e.target.value)}
                  placeholder={t("courseStore.messagePlaceholder")}
                  inputProps={{ maxLength: 200 }}
                  style={{ flexBasis: "100%", backgroundColor: "#fff" }}
                />
                <Button
                  onClick={handleSave}
                  style={{ backgroundColor: colors.save, minWidth: "120px" }}
                >
                  {t("save")}
                </Button>

                <Button
                  onClick={() => setIsFullscreen((prev) => !prev)}
                  style={{
                    backgroundColor: "#777",
                    color: "#fff",
                    minWidth: "140px",
                  }}
                >
                  {isFullscreen ? t("collapse") : t("fullscreen")}
                </Button>

                <Button
                  onClick={handleCancel}
                  style={{
                    backgroundColor: colors.error,
                    minWidth: "120px",
                    color: "#fff",
                  }}
                >
                  {t("cancel")}
                </Button>
              </ButtonGroup>
            </div>
          ) : (
            <ButtonGroup
              style={{ justifyContent: "center", gap: "12px", marginTop: "10px" }}
            >
              {/* В админке курс открывают кнопки ниже; «Выбрать» - только на публичной странице */}
              {!isAdmin && (
                <SelectButton
                  onClick={() => onSelectCourse(course.id)}
                  style={{ backgroundColor: colors.selected }}
                >
                  {t("select")}
                </SelectButton>
              )}

              <Button onClick={() => handleExpand(course.id)}>
                {expandedCourse === course.id ? t("collapse") : t("expand")}
              </Button>

              {isAdmin && (
                <>
                  <Button
                    onClick={() => handleEdit(course.id)}
                    style={{ backgroundColor: colors.edit, color: "#fff" }}
                  >
                    {t("edit")}
                  </Button>

                  <Button
                    onClick={() => setHistoryCourseId(course.id)}
                    style={{ backgroundColor: "#777", color: "#fff" }}
                  >
                    {t("courseHistory.button")}
                  </Button>

                  <Button
                    onClick={() => navigate(`/admin/courses/${course.id}/labs`)}
                    style={{ backgroundColor: colors.buttonBackground, color: "#fff" }}
                  >
                    {t("manageLabs")}
                  </Button>

                  {course.queue_configured && (
                    <Button
                      onClick={() => navigate(`/admin/courses/${course.id}/queue`)}
                      style={{ backgroundColor: colors.buttonBackground, color: "#fff" }}
                    >
                      {t("adminQueue.openButton")}
                    </Button>
                  )}

                  <Button
                    onClick={() => navigate(`/admin/courses/${course.id}/quizzes`)}
                    style={{ backgroundColor: colors.buttonBackground, color: "#fff" }}
                  >
                    {t("quizAdmin.title")}
                  </Button>

                  <Button
                    onClick={() => navigate(`/admin/courses/${course.id}/score-import`)}
                    style={{ backgroundColor: colors.buttonBackground, color: "#fff" }}
                  >
                    {t("scoreImport.link")}
                  </Button>

                  <Button
                    onClick={() => handleDeleteConfirmation(course.id)}
                    style={{ backgroundColor: colors.error, color: "#fff" }}
                  >
                    {t("delete")}
                  </Button>
                </>
              )}
            </ButtonGroup>
          )}
        </CourseCardContainer>
      ))}

      {/* Конфликт сохранения: правки остаются в редакторе */}
      <Dialog open={!!conflictMessage} onClose={() => setConflictMessage(null)}>
        <DialogTitle>{t("courseStore.conflictTitle")}</DialogTitle>
        <DialogContent>{conflictMessage}</DialogContent>
        <DialogActions>
          <Button onClick={() => setConflictMessage(null)}>{t("courseStore.keepEditing")}</Button>
          <Button
            onClick={handleReloadLatest}
            style={{ backgroundColor: colors.error, color: "#fff" }}
          >
            {t("courseStore.loadLatest")}
          </Button>
        </DialogActions>
      </Dialog>

      {historyCourseId && (
        <CourseHistoryDialog
          courseId={historyCourseId}
          onClose={() => setHistoryCourseId(null)}
          onError={(message) => showSnackbar(message, "error")}
          onRestored={() => {
            setHistoryCourseId(null);
            showSnackbar(t("courseHistory.restored"), "success");
            loadCourses(courseStatus).then(setCourses);
          }}
        />
      )}

      {/* Диалог подтверждения удаления */}
      <Dialog open={openConfirmDialog} onClose={handleCancelDelete}>
        <DialogTitle>{t("confirmDeleteTitle")}</DialogTitle>
        <DialogContent>{t("confirmDeleteMessage")}</DialogContent>
        <DialogActions>
          <Button onClick={handleCancelDelete}>{t("cancel")}</Button>
          <Button
            onClick={handleConfirmDelete}
            style={{ backgroundColor: colors.error, color: "#fff" }}
          >
            {t("delete")}
          </Button>
        </DialogActions>
      </Dialog>

      {/* Снэкбар */}
      <Snackbar
        open={snackbar.open}
        autoHideDuration={5000}
        onClose={handleCloseSnackbar}
        anchorOrigin={{ vertical: "bottom", horizontal: "center" }}
      >
        <Alert
          onClose={handleCloseSnackbar}
          severity={snackbar.severity}
          sx={{ width: "100%" }}
        >
          {snackbar.message}
        </Alert>
      </Snackbar>
    </MainContainer>
  );
};
