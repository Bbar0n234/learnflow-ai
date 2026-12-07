import { Square } from "lucide-react";

/**
 * Чем закончился ход, когда он закончился не ответом. Уведомление живёт рядом с
 * лентой, а не внутри неё: лента — содержимое хода, которое после терминального
 * события отдаёт история, а причина остановки в историю не сохраняется вовсе.
 *
 * Отмена намеренно не красная: ошибка стрима рисуется `destructive`-плашкой в
 * `MessageList`, и отмена обязана быть отличима от неё.
 */
export type StreamEndReason = "cancelled";

export function StreamEndNotice({ reason }: { reason: StreamEndReason }) {
  if (reason === "cancelled") {
    return (
      <div
        role="status"
        className="flex items-center gap-2 py-0.5 text-sm text-muted-foreground"
      >
        <Square aria-hidden="true" className="size-2.5 fill-current" />
        <span>Генерация остановлена</span>
      </div>
    );
  }
  return null;
}
