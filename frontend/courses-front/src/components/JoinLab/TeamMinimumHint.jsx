import { useTranslation } from "react-i18next";

import { FieldHint } from "./styled";
import { teamBelowMinimum } from "./state";


// «Минимум участников — 4, в команде сейчас — 2, не принято приглашение — 1».
// Пока минимум не набран, работа команды не оценивается.
export function TeamMinimumHint({ team, sizeMin }) {
  const { t } = useTranslation();
  const shortage = teamBelowMinimum(team, sizeMin);
  if (!shortage) return null;

  return (
    <FieldHint role="note">
      {t("join.team.belowMin", { min: shortage.min, members: shortage.members })}
      {shortage.pending > 0 && t("join.team.belowMinPending", { count: shortage.pending })}
      {t("join.team.belowMinNote")}
    </FieldHint>
  );
}
