import { useEffect, useRef, useState } from "react";
import { getWebEventCatalog, PublicApiError } from "./api";
import type { WebEventCatalogItem, WebEventCatalogPeriod, WebEventCatalogState } from "./types";

const STATUS_LABELS: Record<WebEventCatalogState, string> = {
  open: "Регистрация открыта",
  not_yet_open: "Регистрация скоро откроется",
  closed: "Регистрация закрыта",
  full: "Нет свободных мест",
  unavailable: "Регистрация недоступна",
  past: "Мероприятие завершено",
};

function formatDate(item: WebEventCatalogItem): string {
  let timezone = item.timezone || "Europe/Moscow";
  try { new Intl.DateTimeFormat("ru-RU", { timeZone: timezone }); }
  catch { timezone = "Europe/Moscow"; }
  return new Intl.DateTimeFormat("ru-RU", {
    day: "numeric", month: "long", year: "numeric", hour: "2-digit", minute: "2-digit",
    timeZone: timezone,
  }).format(new Date(item.starts_at));
}

function CatalogImage({ item }: { item: WebEventCatalogItem }) {
  const [failed, setFailed] = useState(false);
  if (!item.image_url || failed) return (
    <div className="catalog-image-fallback" role="img" aria-label={`Изображение мероприятия «${item.title}» недоступно`}>
      <img src="/logo.png" alt="" aria-hidden="true" />
    </div>
  );
  return <img className="catalog-image" src={item.image_url} alt={`Мероприятие «${item.title}»`}
    loading="lazy" referrerPolicy="no-referrer" onError={() => setFailed(true)} />;
}

function EventCard({ item, period }: { item: WebEventCatalogItem; period: WebEventCatalogPeriod }) {
  const href = `${item.canonical_public_path}${item.occurrence_id ? `?occurrence=${encodeURIComponent(item.occurrence_id)}` : ""}`;
  const action = period === "upcoming" && item.registration_state !== "past";
  return (
    <article className="catalog-card">
      <div className="catalog-image-wrap"><CatalogImage key={item.image_url} item={item} /></div>
      <div className="catalog-card-body">
        <p className="catalog-date">{formatDate(item)}</p>
        <h2>{item.title}</h2>
        {item.short_description ? <p className="catalog-description">{item.short_description}</p> : null}
        {item.location_name ? <p className="catalog-location">{item.location_name}</p> : null}
        <p className="catalog-status">{STATUS_LABELS[item.registration_state]}</p>
        {action ? <a className={item.registration_state === "open" ? "catalog-action catalog-action-primary" : "catalog-action"} href={href}>
          {item.registration_state === "open" ? "Записаться" : "Подробнее"}
        </a> : null}
      </div>
    </article>
  );
}

export default function EventCatalog() {
  const [period, setPeriod] = useState<WebEventCatalogPeriod>("upcoming");
  const [items, setItems] = useState<WebEventCatalogItem[]>([]);
  const [cursor, setCursor] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);
  const [loadingMore, setLoadingMore] = useState(false);
  const [error, setError] = useState(false);
  const [moreError, setMoreError] = useState(false);
  const [attempt, setAttempt] = useState(0);
  const generation = useRef(0);
  const pending = useRef<AbortController | null>(null);
  const morePending = useRef(false);

  useEffect(() => {
    document.title = "Мероприятия общины — Среди Своих";
    const requestGeneration = ++generation.current;
    pending.current?.abort();
    const controller = new AbortController();
    pending.current = controller;
    morePending.current = false;
    setItems([]); setCursor(null); setLoading(true); setLoadingMore(false);
    setError(false); setMoreError(false);
    getWebEventCatalog(period, undefined, controller.signal).then((page) => {
      if (controller.signal.aborted || requestGeneration !== generation.current) return;
      setItems(page.items); setCursor(page.nextCursor); setLoading(false);
    }).catch((cause: unknown) => {
      if (controller.signal.aborted || requestGeneration !== generation.current) return;
      setError(true); setLoading(false);
      if (!(cause instanceof PublicApiError)) { /* Network errors share the safe retry state. */ }
    });
    return () => { controller.abort(); generation.current += 1; };
  }, [period, attempt]);

  const loadMore = () => {
    if (!cursor || morePending.current || loading || error) return;
    morePending.current = true;
    setLoadingMore(true); setMoreError(false);
    const requestGeneration = generation.current;
    const controller = new AbortController();
    pending.current = controller;
    getWebEventCatalog(period, cursor, controller.signal).then((page) => {
      if (controller.signal.aborted || requestGeneration !== generation.current) return;
      setItems((current) => {
        const seen = new Set(current.map((item) => `${item.event_id}:${item.occurrence_id ?? ""}`));
        return [...current, ...page.items.filter((item) => {
          const key = `${item.event_id}:${item.occurrence_id ?? ""}`;
          if (seen.has(key)) return false;
          seen.add(key);
          return true;
        })];
      });
      setCursor(page.nextCursor); setLoadingMore(false); morePending.current = false;
    }).catch(() => {
      if (controller.signal.aborted || requestGeneration !== generation.current) return;
      setMoreError(true); setLoadingMore(false); morePending.current = false;
    });
  };

  return (
    <div className="page-shell">
      <header className="brand-header"><a className="brand-link" href="#main-content" aria-label="Среди Своих — к содержимому">
        <img src="/logo.png" alt="Среди Своих" width="184" height="74" />
      </a></header>
      <main id="main-content" className="catalog-main">
        <div className="catalog-heading"><h1>Мероприятия общины</h1><p>Встречи, праздники и события нашей общины</p></div>
        <div className="catalog-tabs" role="tablist" aria-label="Период мероприятий">
          {(["upcoming", "past"] as const).map((value, index) => <button key={value} type="button" role="tab"
            id={`catalog-tab-${value}`} aria-selected={period === value} aria-controls="catalog-panel"
            tabIndex={period === value ? 0 : -1}
            onKeyDown={(event) => {
              if (event.key !== "ArrowLeft" && event.key !== "ArrowRight" && event.key !== "Home" && event.key !== "End") return;
              event.preventDefault();
              const next = event.key === "Home" ? 0 : event.key === "End" ? 1 : (index + (event.key === "ArrowRight" ? 1 : -1) + 2) % 2;
              const nextPeriod = (["upcoming", "past"] as const)[next];
              setPeriod(nextPeriod);
              document.getElementById(`catalog-tab-${nextPeriod}`)?.focus();
            }}
            onClick={() => setPeriod(value)}>{value === "upcoming" ? "Предстоящие" : "Прошедшие"}</button>)}
        </div>
        <section id="catalog-panel" role="tabpanel" aria-labelledby={`catalog-tab-${period}`} aria-busy={loading || loadingMore}>
          {loading ? <div className="catalog-grid" aria-label="Загружаем мероприятия">
            {Array.from({ length: 6 }, (_, index) => <div className="catalog-card catalog-skeleton" key={index} aria-hidden="true">
              <div className="skeleton catalog-skeleton-image" /><div className="catalog-card-body"><div className="skeleton skeleton-title" /><div className="skeleton skeleton-line" /></div>
            </div>)}<span className="sr-only">Загружаем мероприятия</span>
          </div> : error ? <div className="catalog-state" role="alert"><p>Не удалось загрузить мероприятия</p>
            <button type="button" onClick={() => setAttempt((value) => value + 1)}>Попробовать снова</button></div>
            : items.length === 0 ? <p className="catalog-state">{period === "upcoming" ? "Пока нет предстоящих мероприятий" : "Пока нет прошедших мероприятий"}</p>
              : <div className="catalog-grid">{items.map((item) => <EventCard key={`${item.event_id}:${item.occurrence_id ?? ""}`} item={item} period={period} />)}</div>}
          {moreError ? <p className="catalog-more-error" role="alert">Не удалось загрузить следующую страницу.</p> : null}
          {!loading && !error && cursor ? <button className="catalog-more" type="button" disabled={loadingMore} onClick={loadMore}>
            {loadingMore ? "Загружаем…" : moreError ? "Попробовать снова" : "Показать ещё"}
          </button> : null}
        </section>
      </main>
      <footer className="site-footer"><span>Местная иудейская религиозная организация «Среди Своих»</span></footer>
    </div>
  );
}
