import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen, waitFor, fireEvent, cleanup } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import App from "./App";
import EventCatalog from "./EventCatalog";
import { getWebEventCatalog } from "./api";
import type { WebEventCatalogItem, WebEventCatalogPage } from "./types";

vi.mock("./api", async (importOriginal) => {
  const original = await importOriginal<typeof import("./api")>();
  return { ...original, getWebEventCatalog: vi.fn() };
});

const item: WebEventCatalogItem = {
  event_id: "123e4567-e89b-12d3-a456-426614174000", title: "Зимняя встреча",
  short_description: "Встречаемся вместе", image_url: "https://example.com/photo.jpg",
  location_name: "Москва", category: "community", canonical_public_path: "/events/zimnyaya-vstrecha",
  occurrence_id: "123e4567-e89b-12d3-a456-426614174001",
  starts_at: "2026-12-20T18:00:00+03:00", ends_at: null, timezone: "Europe/Moscow",
  registration_state: "open",
};
const page = (items: WebEventCatalogItem[] = [item], nextCursor: string | null = null): WebEventCatalogPage => ({
  items, nextCursor, hasMore: nextCursor !== null,
});
const deferred = () => {
  let resolve!: (value: WebEventCatalogPage) => void;
  const promise = new Promise<WebEventCatalogPage>((done) => { resolve = done; });
  return { promise, resolve };
};

beforeEach(() => {
  vi.mocked(getWebEventCatalog).mockReset();
  window.history.replaceState(null, "", "/");
});
afterEach(() => cleanup());

describe("public event catalog", () => {
  it("renders at the root without registration or authentication requests", async () => {
    vi.mocked(getWebEventCatalog).mockResolvedValue(page());
    const fetchSpy = vi.spyOn(globalThis, "fetch");
    render(<App />);
    expect(await screen.findByRole("heading", { name: "Мероприятия общины" })).toBeInTheDocument();
    expect(screen.getByRole("tab", { name: "Предстоящие" })).toHaveAttribute("aria-selected", "true");
    expect(await screen.findByText("Зимняя встреча")).toBeInTheDocument();
    expect(fetchSpy).not.toHaveBeenCalled();
    fetchSpy.mockRestore();
  });

  it("shows an upcoming card and occurrence-aware registration link", async () => {
    vi.mocked(getWebEventCatalog).mockResolvedValue(page());
    render(<EventCatalog />);
    expect(await screen.findByRole("link", { name: "Записаться" })).toHaveAttribute("href",
      `/events/zimnyaya-vstrecha?occurrence=${item.occurrence_id}`);
    expect(screen.getByText("Встречаемся вместе")).toBeInTheDocument();
    expect(screen.getByText("Москва")).toBeInTheDocument();
    expect(screen.getByText("Регистрация открыта")).toBeInTheDocument();
    expect(screen.getByText(/20 декабря 2026/)).toBeInTheDocument();
  });

  it("switches tabs by keyboard and never links past events to registration", async () => {
    vi.mocked(getWebEventCatalog).mockResolvedValueOnce(page()).mockResolvedValueOnce(page([{ ...item, registration_state: "past" }]));
    render(<EventCatalog />);
    await screen.findByRole("link", { name: "Записаться" });
    fireEvent.keyDown(screen.getByRole("tab", { name: "Предстоящие" }), { key: "ArrowRight" });
    expect(screen.getByRole("tab", { name: "Прошедшие" })).toHaveAttribute("aria-selected", "true");
    expect(await screen.findByText("Мероприятие завершено")).toBeInTheDocument();
    expect(screen.queryByRole("link", { name: /Записаться|Подробнее/ })).not.toBeInTheDocument();
    expect(getWebEventCatalog).toHaveBeenLastCalledWith("past", undefined, expect.any(AbortSignal));
  });

  it("shows skeleton, empty state, error and retry", async () => {
    const first = deferred();
    vi.mocked(getWebEventCatalog).mockReturnValueOnce(first.promise).mockRejectedValueOnce(new Error("offline")).mockResolvedValueOnce(page([]));
    const user = userEvent.setup();
    render(<EventCatalog />);
    expect(screen.getByText("Загружаем мероприятия")).toBeInTheDocument();
    first.resolve(page());
    await screen.findByText("Зимняя встреча");
    await user.click(screen.getByRole("tab", { name: "Прошедшие" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("Не удалось загрузить мероприятия");
    await user.click(screen.getByRole("button", { name: "Попробовать снова" }));
    expect(await screen.findByText("Пока нет прошедших мероприятий")).toBeInTheDocument();
  });

  it("paginates once per click, deduplicates cards and retries a failed page", async () => {
    const second = deferred();
    vi.mocked(getWebEventCatalog).mockResolvedValueOnce(page([item], "next"))
      .mockReturnValueOnce(second.promise)
      .mockRejectedValueOnce(new Error("offline"))
      .mockResolvedValueOnce(page([{ ...item, event_id: "223e4567-e89b-12d3-a456-426614174000", title: "Другая встреча" }]));
    render(<EventCatalog />);
    await screen.findByText("Зимняя встреча");
    fireEvent.click(screen.getByRole("button", { name: "Показать ещё" }));
    fireEvent.click(screen.getByRole("button", { name: "Загружаем…" }));
    expect(getWebEventCatalog).toHaveBeenCalledTimes(2);
    second.resolve(page([item], "another"));
    await waitFor(() => expect(screen.getAllByText("Зимняя встреча")).toHaveLength(1));
    fireEvent.click(screen.getByRole("button", { name: "Показать ещё" }));
    expect(await screen.findByText("Не удалось загрузить следующую страницу.")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Попробовать снова" }));
    expect(await screen.findByText("Другая встреча")).toBeInTheDocument();
    expect(getWebEventCatalog).toHaveBeenLastCalledWith("upcoming", "another", expect.any(AbortSignal));
  });

  it("ignores a stale response after switching tabs", async () => {
    const first = deferred();
    vi.mocked(getWebEventCatalog).mockReturnValueOnce(first.promise).mockResolvedValueOnce(page([]));
    render(<EventCatalog />);
    fireEvent.click(screen.getByRole("tab", { name: "Прошедшие" }));
    expect(await screen.findByText("Пока нет прошедших мероприятий")).toBeInTheDocument();
    first.resolve(page());
    await waitFor(() => expect(screen.queryByText("Зимняя встреча")).not.toBeInTheDocument());
  });

  it("uses branded fallback for missing or broken images", async () => {
    vi.mocked(getWebEventCatalog).mockResolvedValue(page([{ ...item, image_url: null }, { ...item, event_id: "223e4567-e89b-12d3-a456-426614174000", image_url: "https://example.com/broken.jpg" }]));
    render(<EventCatalog />);
    expect(await screen.findAllByRole("img", { name: /Изображение мероприятия/ })).toHaveLength(1);
    fireEvent.error(screen.getByRole("img", { name: `Мероприятие «${item.title}»` }));
    expect(screen.getAllByRole("img", { name: /Изображение мероприятия/ })).toHaveLength(2);
  });
});
