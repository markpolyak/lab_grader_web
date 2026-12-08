// Sorting of the course's quiz list, remembered in a cookie between visits.

export const SORT_COOKIE = "quizListSort";
const COOKIE_MAX_AGE = 365 * 24 * 60 * 60;

// Column -> value of a quiz summary (GET .../quizzes). A quiz that failed to
// parse has only id and error: it sorts by id, its other values are empty.
export const SORT_COLUMNS = {
  title: (quiz) => quiz.title || quiz.id,
  short_name: (quiz) => quiz.short_name,
  questions: (quiz) => quiz.questions,
  max_points: (quiz) => quiz.max_points,
  seconds_per_question: (quiz) => quiz.seconds_per_question,
};

const DIRECTIONS = ["asc", "desc"];

// "Квиз 2" before "Квиз 10", case-insensitive.
const collator = new Intl.Collator("ru", { numeric: true, sensitivity: "base" });

const isEmpty = (value) => value === undefined || value === null || value === "";

// "10,5" from a Russian-locale course is a number too.
const asNumber = (value) => {
  if (typeof value === "number") return value;
  const n = Number(String(value).replace(",", "."));
  return Number.isFinite(n) ? n : null;
};

// "18.11" or "18.11.2026" - the date of the lecture, as the sheet's column is
// usually named. Without this "02.12" is the number 2.12 and comes first.
const DATE_RE = /^(\d{1,2})\.(\d{1,2})(?:\.(\d{2}|\d{4}))?$/;

const asDate = (value) => {
  const match = typeof value === "string" ? DATE_RE.exec(value.trim()) : null;
  if (!match) return null;
  const [day, month] = [Number(match[1]), Number(match[2])];
  if (day < 1 || day > 31 || month < 1 || month > 12) return null;
  const year = match[3] === undefined ? null : Number(match[3].length === 2 ? `20${match[3]}` : match[3]);
  return { year, monthDay: month * 100 + day };
};

function compareValues(a, b) {
  const da = asDate(a);
  const db = asDate(b);
  if (da && db) {
    // A year counts only when both have one.
    if (da.year !== null && db.year !== null && da.year !== db.year) return da.year - db.year;
    return da.monthDay - db.monthDay;
  }
  const na = asNumber(a);
  const nb = asNumber(b);
  if (na !== null && nb !== null) return na - nb;
  return collator.compare(String(a), String(b));
}

// A new array; empty values go last in either direction. Without a valid
// sort the server's order is kept.
export function sortQuizzes(quizzes, sort) {
  const value = sort && SORT_COLUMNS[sort.column];
  if (!value) return quizzes;
  const sign = sort.direction === "desc" ? -1 : 1;
  return [...quizzes].sort((qa, qb) => {
    const a = value(qa);
    const b = value(qb);
    if (isEmpty(a) || isEmpty(b)) return isEmpty(a) - isEmpty(b);
    return sign * compareValues(a, b);
  });
}

// A click on a column header: the same column flips the direction, another
// one starts ascending.
export function nextSort(sort, column) {
  if (sort && sort.column === column) {
    return { column, direction: sort.direction === "asc" ? "desc" : "asc" };
  }
  return { column, direction: "asc" };
}

// From document.cookie; anything unknown (an old column, a hand-edited value)
// is ignored rather than trusted.
export function readSortCookie(cookieString) {
  for (const part of (cookieString || "").split(";")) {
    const [name, ...rest] = part.trim().split("=");
    if (name !== SORT_COOKIE) continue;
    const [column, direction] = decodeURIComponent(rest.join("=")).split(".");
    if (SORT_COLUMNS[column] && DIRECTIONS.includes(direction)) return { column, direction };
    return null;
  }
  return null;
}

export function sortCookie(sort) {
  const value = encodeURIComponent(`${sort.column}.${sort.direction}`);
  return `${SORT_COOKIE}=${value}; Path=/; Max-Age=${COOKIE_MAX_AGE}; SameSite=Lax`;
}
