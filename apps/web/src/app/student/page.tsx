"use client";

import { FormEvent, useCallback, useEffect, useMemo, useState } from "react";
import Link from "next/link";
import styles from "./student.module.css";
import { newIdempotencyKey, readInitData, studentApi } from "./telegram";

type View = "profile" | "plan" | "checkin" | "history" | "intake";

type Profile = {
  id: string;
  first_name?: string | null;
  grade?: string | null;
  track?: string | null;
  guardian_consent?: boolean | null;
  created_at?: string | null;
};

type PlanItem = {
  id?: string;
  resource_version_id: string;
  duration_minutes?: number;
  stage_code?: string;
  prerequisites?: unknown;
};

type ActivePlanResponse = {
  status: string;
  plan?: { revision_no?: number; items?: PlanItem[]; sessions?: unknown[]; created_at?: string } | null;
  total_duration_minutes?: number;
  total_items?: number;
  message?: string;
};

type ProgressLog = {
  id?: string;
  revision_no?: number;
  completion_rate?: number | null;
  duration_spent_minutes?: number;
  completed_units?: string[] | null;
  missed_units?: string[] | null;
  student_notes?: string | null;
  created_at?: string | null;
};

type HistoryResponse = { total_logs?: number; logs?: ProgressLog[] };

const GRADES: { value: string; label: string }[] = [
  { value: "G10", label: "پایه دهم" },
  { value: "G11", label: "پایه یازدهم" },
  { value: "G12", label: "پایه دوازدهم" },
];

const TRACKS: { value: string; label: string }[] = [
  { value: "general", label: "علوم انسانی" },
  { value: "mathematics", label: "ریاضی و فیزیک" },
  { value: "experimental", label: "علوم تجربی" },
  { value: "humanities", label: "مطالعات انسانی" },
];

const NAV: { id: View; label: string }[] = [
  { id: "profile", label: "پروفایل" },
  { id: "plan", label: "برنامه فعال" },
  { id: "checkin", label: "ثبت پیشرفت روزانه" },
  { id: "history", label: "تاریخچه" },
  { id: "intake", label: "مشاوره جدید" },
];

function gradeLabel(value?: string | null) {
  return GRADES.find((item) => item.value === value)?.label ?? (value || "ثبت نشده");
}

function trackLabel(value?: string | null) {
  return TRACKS.find((item) => item.value === value)?.label ?? (value || "ثبت نشده");
}

function formatDate(value?: string | null) {
  if (!value) return "";
  const parsed = new Date(value);
  return Number.isNaN(parsed.getTime()) ? "" : parsed.toLocaleString("fa-IR");
}

export default function StudentPage() {
  const [tma, setTma] = useState<string | null>(null);
  const [checked, setChecked] = useState(false);
  const [view, setView] = useState<View>("profile");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [message, setMessage] = useState("");

  const [profile, setProfile] = useState<Profile | null>(null);
  const [grade, setGrade] = useState("");
  const [track, setTrack] = useState("");
  const [consent, setConsent] = useState(false);

  const [plan, setPlan] = useState<ActivePlanResponse | null>(null);
  const [history, setHistory] = useState<ProgressLog[]>([]);

  const [completed, setCompleted] = useState<string[]>([]);
  const [missed, setMissed] = useState<string[]>([]);
  const [minutes, setMinutes] = useState("60");
  const [notes, setNotes] = useState("");

  const [stageCode, setStageCode] = useState("konkur");
  const [intakeGrade, setIntakeGrade] = useState("G12");
  const [intakeTrack, setIntakeTrack] = useState("experimental");
  const [capacity, setCapacity] = useState("120");
  const [goal, setGoal] = useState("exam");

  useEffect(() => {
    setTma(readInitData());
    setChecked(true);
  }, []);

  const run = useCallback(async (work: () => Promise<void>) => {
    setBusy(true);
    setError("");
    setMessage("");
    try {
      await work();
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "درخواست شما پذیرفته نشد.");
    } finally {
      setBusy(false);
    }
  }, []);

  const loadProfile = useCallback(
    async (credential: string) => {
      const result = await studentApi<Profile>("identity/me", { tma: credential });
      if (!result.ok) throw new Error(result.message);
      setProfile(result.data);
      setGrade(result.data.grade ?? "");
      setTrack(result.data.track ?? "");
      setConsent(Boolean(result.data.guardian_consent));
    },
    [],
  );

  const loadPlan = useCallback(async (credential: string) => {
    const result = await studentApi<ActivePlanResponse>("consultation/active-plan", { tma: credential });
    if (!result.ok) throw new Error(result.message);
    setPlan(result.data);
  }, []);

  const loadHistory = useCallback(async (credential: string) => {
    const result = await studentApi<HistoryResponse>("consultation/history", { tma: credential });
    if (!result.ok) throw new Error(result.message);
    setHistory(result.data.logs ?? []);
  }, []);

  useEffect(() => {
    if (!checked || !tma) return;
    void run(async () => {
      await loadProfile(tma);
    });
  }, [checked, tma, run, loadProfile]);

  const planItems = useMemo(() => plan?.plan?.items ?? [], [plan]);

  function go(next: View) {
    if (!tma) return;
    setView(next);
    void run(async () => {
      if (next === "plan") await loadPlan(tma);
      if (next === "history") await loadHistory(tma);
      if (next === "checkin") await loadPlan(tma);
      if (next === "profile") await loadProfile(tma);
    });
  }

  async function saveProfile(event: FormEvent) {
    event.preventDefault();
    if (!tma) return;
    await run(async () => {
      const result = await studentApi<Profile>("identity/me", {
        method: "PATCH",
        tma,
        body: { grade: grade || null, track: track || null, guardian_consent: consent },
      });
      if (!result.ok) throw new Error(result.message);
      setProfile(result.data);
      setMessage("پروفایل شما ذخیره شد.");
    });
  }

  async function submitProgress(event: FormEvent) {
    event.preventDefault();
    if (!tma) return;
    if (completed.length === 0 && missed.length === 0) {
      setError("حداقل یک درس انجام‌شده یا ازدست‌رفته را انتخاب کنید.");
      return;
    }
    await run(async () => {
      const result = await studentApi<{ status?: string; revision_no?: number }>("consultation/progress", {
        method: "POST",
        tma,
        idempotencyKey: newIdempotencyKey(),
        body: {
          completed_units: completed,
          missed_units: missed,
          duration_spent_minutes: Number(minutes) || 0,
          student_notes: notes.trim() ? notes.trim() : null,
        },
      });
      if (!result.ok) throw new Error(result.message);
      setCompleted([]);
      setMissed([]);
      setNotes("");
      setMessage("پیشرفت شما ثبت شد.");
    });
  }

  async function submitIntake(event: FormEvent) {
    event.preventDefault();
    if (!tma) return;
    await run(async () => {
      const result = await studentApi<{ status?: string }>("consultation/intake", {
        method: "POST",
        tma,
        idempotencyKey: newIdempotencyKey(),
        body: {
          stage_code: stageCode,
          grade: intakeGrade,
          track: intakeTrack,
          daily_study_capacity_minutes: Number(capacity) || 120,
          weak_subjects: [],
          goal_code: goal,
          study_days: [0, 1, 2, 3, 4, 5, 6],
        },
      });
      if (!result.ok) throw new Error(result.message);
      setMessage("درخواست مشاوره ثبت شد.");
      setView("plan");
      await loadPlan(tma);
    });
  }

  if (!checked) {
    return (
      <main className={styles.page} dir="rtl" lang="fa">
        <p className={styles.empty}>در حال بارگذاری…</p>
      </main>
    );
  }

  if (!tma) {
    return (
      <main className={styles.page} dir="rtl" lang="fa">
        <header className={styles.header}>
          <p className={styles.eyebrow}>کونکور</p>
          <h1>این بخش فقط از داخل تلگرام باز می‌شود</h1>
          <p className={styles.description}>
            برای مشاهده برنامه تحصیلی و ثبت پیشرفت روزانه، این صفحه را از طریق ربات تلگرام کونکور باز کنید.
          </p>
        </header>
        <section className={styles.card}>
          <p className={styles.hint}>
            اگر این صفحه را در مرورگر معمولی باز کرده‌اید، امکان ورود وجود ندارد. ربات تلگرام کونکور را باز کنید و از
            دکمه‌ی «مشاوره» استفاده کنید.
          </p>
          <div className={styles.actions}>
            <Link href="/">بازگشت به صفحه اصلی</Link>
          </div>
        </section>
      </main>
    );
  }

  return (
    <main className={styles.page} dir="rtl" lang="fa">
      <header className={styles.header}>
        <p className={styles.eyebrow}>کونکور</p>
        <h1>پنل دانش‌آموز</h1>
        <p className={styles.description}>برنامه‌ی تحصیلی، ثبت پیشرفت روزانه و تاریخچه‌ی شما.</p>
      </header>

      {error && (
        <div role="alert" className={`${styles.notice} ${styles.noticeError}`}>
          {error}
        </div>
      )}
      {message && (
        <div role="status" className={styles.notice}>
          {message}
        </div>
      )}

      <nav className={styles.nav} aria-label="بخش‌های پنل">
        {NAV.map((item) => (
          <button
            key={item.id}
            type="button"
            onClick={() => go(item.id)}
            disabled={busy}
            aria-current={view === item.id ? "page" : undefined}
          >
            {item.label}
          </button>
        ))}
      </nav>

      {view === "profile" && (
        <section className={styles.card} aria-labelledby="profile-title">
          <h2 id="profile-title">پروفایل و رضایت</h2>
          <p className={styles.hint}>پایه، رشته و رضایت ولی را اینجا مشخص کنید.</p>
          <form onSubmit={saveProfile} className={styles.stack}>
            <div className={styles.fields}>
              <label className={styles.field} htmlFor="student-grade">
                پایه
                <select id="student-grade" value={grade} onChange={(e) => setGrade(e.target.value)} disabled={busy}>
                  <option value="">انتخاب کنید</option>
                  {GRADES.map((item) => (
                    <option key={item.value} value={item.value}>
                      {item.label}
                    </option>
                  ))}
                </select>
              </label>
              <label className={styles.field} htmlFor="student-track">
                رشته
                <select id="student-track" value={track} onChange={(e) => setTrack(e.target.value)} disabled={busy}>
                  <option value="">انتخاب کنید</option>
                  {TRACKS.map((item) => (
                    <option key={item.value} value={item.value}>
                      {item.label}
                    </option>
                  ))}
                </select>
              </label>
            </div>
            <label className={styles.check}>
              <input
                type="checkbox"
                checked={consent}
                onChange={(e) => setConsent(e.target.checked)}
                disabled={busy}
              />
              رضایت ولی برای استفاده از مشاوره هوشمند
            </label>
            <div className={styles.actions}>
              <button className={`${styles.button} ${styles.primary}`} type="submit" disabled={busy}>
                {busy ? "در حال ذخیره…" : "ذخیره پروفایل"}
              </button>
              {profile?.first_name && <span className={styles.hint}>{profile.first_name}</span>}
            </div>
          </form>
        </section>
      )}

      {view === "plan" && (
        <section className={styles.card} aria-labelledby="plan-title">
          <h2 id="plan-title">برنامه فعال</h2>
          {!plan && <p className={styles.hint}>در حال بارگذاری…</p>}
          {plan && plan.status === "not_found" && (
            <p className={styles.empty}>هنوز برنامه‌ای ندارید. از بخش «مشاوره جدید» شروع کنید.</p>
          )}
          {plan && plan.status === "awaiting_content" && (
            <p className={styles.empty}>{plan.message || "منابع تأییدشده یافت نشد."}</p>
          )}
          {plan && plan.status === "active" && (
            <>
              <p className={styles.hint}>
                دوره {plan.plan?.revision_no ?? "—"} · مجموع {plan.total_items ?? 0} درس ·{" "}
                {Math.round(plan.total_duration_minutes ?? 0)} دقیقه
              </p>
              <ul className={styles.list}>
                {planItems.map((item, index) => (
                  <li key={item.id ?? item.resource_version_id ?? index} className={styles.item}>
                    <h3>درس {index + 1}</h3>
                    <p className={styles.meta}>
                      {item.duration_minutes ?? 0} دقیقه
                      {item.stage_code ? ` · ${item.stage_code}` : ""}
                    </p>
                  </li>
                ))}
              </ul>
            </>
          )}
        </section>
      )}

      {view === "checkin" && (
        <section className={styles.card} aria-labelledby="checkin-title">
          <h2 id="checkin-title">ثبت پیشرفت روزانه</h2>
          <p className={styles.hint}>درس‌هایی که انجام داده‌اید یا از دست داده‌اید را انتخاب کنید.</p>
          {planItems.length === 0 ? (
            <p className={styles.empty}>برنامه فعالی وجود ندارد.</p>
          ) : (
            <form onSubmit={submitProgress} className={styles.stack}>
              <ul className={styles.list}>
                {planItems.map((item, index) => {
                  const key = item.resource_version_id;
                  const isDone = completed.includes(key);
                  const isMissed = missed.includes(key);
                  return (
                    <li key={item.id ?? key ?? index} className={styles.item}>
                      <h3>درس {index + 1}</h3>
                      <div className={styles.actions}>
                        <label className={styles.check}>
                          <input
                            type="checkbox"
                            checked={isDone}
                            disabled={busy}
                            onChange={(e) => {
                              setCompleted((prev) => (e.target.checked ? [...prev, key] : prev.filter((v) => v !== key)));
                              if (e.target.checked) setMissed((prev) => prev.filter((v) => v !== key));
                            }}
                          />
                          انجام شد
                        </label>
                        <label className={styles.check}>
                          <input
                            type="checkbox"
                            checked={isMissed}
                            disabled={busy}
                            onChange={(e) => {
                              setMissed((prev) => (e.target.checked ? [...prev, key] : prev.filter((v) => v !== key)));
                              if (e.target.checked) setCompleted((prev) => prev.filter((v) => v !== key));
                            }}
                          />
                          انجام نشد
                        </label>
                      </div>
                    </li>
                  );
                })}
              </ul>
              <label className={styles.field} htmlFor="minutes">
                زمان صرف‌شده (دقیقه)
                <input
                  id="minutes"
                  type="number"
                  min={0}
                  max={1440}
                  value={minutes}
                  onChange={(e) => setMinutes(e.target.value)}
                  disabled={busy}
                />
              </label>
              <label className={styles.field} htmlFor="notes">
                یادداشت روزانه
                <textarea
                  id="notes"
                  value={notes}
                  onChange={(e) => setNotes(e.target.value)}
                  disabled={busy}
                  placeholder="اختیاری"
                />
              </label>
              <div className={styles.actions}>
                <button className={`${styles.button} ${styles.primary}`} type="submit" disabled={busy}>
                  {busy ? "در حال ثبت…" : "ثبت پیشرفت"}
                </button>
              </div>
            </form>
          )}
        </section>
      )}

      {view === "history" && (
        <section className={styles.card} aria-labelledby="history-title">
          <h2 id="history-title">تاریخچه پیشرفت</h2>
          {history.length === 0 ? (
            <p className={styles.empty}>هنوز پیشرفتی ثبت نشده است.</p>
          ) : (
            <ul className={styles.list}>
              {history.map((log, index) => (
                <li key={log.id ?? index} className={styles.item}>
                  <h3>
                    {formatDate(log.created_at) || `رویداد ${index + 1}`}
                    {typeof log.completion_rate === "number" && (
                      <span className={styles.badge}> {Math.round(log.completion_rate * 100)}%</span>
                    )}
                  </h3>
                  <p className={styles.meta}>
                    انجام‌شده: {log.completed_units?.length ?? 0} · انجام‌نشده: {log.missed_units?.length ?? 0} ·{" "}
                    {log.duration_spent_minutes ?? 0} دقیقه
                    {log.revision_no ? ` · دوره ${log.revision_no}` : ""}
                  </p>
                  {log.student_notes && <p className={styles.hint}>{log.student_notes}</p>}
                </li>
              ))}
            </ul>
          )}
        </section>
      )}

      {view === "intake" && (
        <section className={styles.card} aria-labelledby="intake-title">
          <h2 id="intake-title">مشاوره جدید</h2>
          <p className={styles.hint}>مشخصات مطالعه‌ی خود را وارد کنید تا برنامه‌ی شما ساخته شود.</p>
          <form onSubmit={submitIntake} className={styles.stack}>
            <div className={styles.fields}>
              <label className={styles.field} htmlFor="intake-stage">
                مقطع
                <select
                  id="intake-stage"
                  value={stageCode}
                  onChange={(e) => setStageCode(e.target.value)}
                  disabled={busy}
                >
                  <option value="konkur">کنکور</option>
                  <option value="upper_secondary">متوسطه دوم</option>
                </select>
              </label>
              <label className={styles.field} htmlFor="intake-grade">
                پایه
                <select
                  id="intake-grade"
                  value={intakeGrade}
                  onChange={(e) => setIntakeGrade(e.target.value)}
                  disabled={busy}
                >
                  {GRADES.map((item) => (
                    <option key={item.value} value={item.value}>
                      {item.label}
                    </option>
                  ))}
                </select>
              </label>
              <label className={styles.field} htmlFor="intake-track">
                رشته
                <select
                  id="intake-track"
                  value={intakeTrack}
                  onChange={(e) => setIntakeTrack(e.target.value)}
                  disabled={busy}
                >
                  {TRACKS.map((item) => (
                    <option key={item.value} value={item.value}>
                      {item.label}
                    </option>
                  ))}
                </select>
              </label>
              <label className={styles.field} htmlFor="intake-capacity">
                ظرفیت مطالعه روزانه (دقیقه)
                <input
                  id="intake-capacity"
                  type="number"
                  min={15}
                  max={720}
                  value={capacity}
                  onChange={(e) => setCapacity(e.target.value)}
                  disabled={busy}
                />
              </label>
              <label className={styles.field} htmlFor="intake-goal">
                هدف
                <select id="intake-goal" value={goal} onChange={(e) => setGoal(e.target.value)} disabled={busy}>
                  <option value="exam">آماده‌سازی آزمون</option>
                  <option value="school">درس مدرسه</option>
                  <option value="review">مرور</option>
                </select>
              </label>
            </div>
            <div className={styles.actions}>
              <button className={`${styles.button} ${styles.primary}`} type="submit" disabled={busy}>
                {busy ? "در حال ارسال…" : "ساخت برنامه"}
              </button>
            </div>
          </form>
        </section>
      )}
    </main>
  );
}
