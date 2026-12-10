/* Current effective-dated, effective-sequenced job row. %P(1) = alias of the outer job row */
%P(1).EFFDT = (
   SELECT MAX(J_ED.EFFDT) FROM %Table(JOB) J_ED
   WHERE J_ED.EMPLID = %P(1).EMPLID AND J_ED.EMPL_RCD = %P(1).EMPL_RCD AND J_ED.EFFDT <= %CurrentDateIn)
AND %P(1).EFFSEQ = (
   SELECT MAX(J_ES.EFFSEQ) FROM %Table(JOB) J_ES
   WHERE J_ES.EMPLID = %P(1).EMPLID AND J_ES.EMPL_RCD = %P(1).EMPL_RCD AND J_ES.EFFDT = %P(1).EFFDT)
