-- Read-only paper audit. Supply psql variables sale_symbol, sale_date, cash_as_of,
-- income_symbol, income_date and income_amount. Use ISO dates and numeric amounts.
-- Check one fee-bearing exit, distribution, cash adjustment and day-anchor change
-- against the authorized statement. The duplicate check is portfolio-scoped.
BEGIN TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY;
SET LOCAL statement_timeout = '10s';
SET LOCAL lock_timeout = '1s';

-- Include other timestamps on the same trading day, not only the exact second of the statement.
SELECT o.source, count(*) AS sale_rows, sum(e.qty) AS shares,
       count(*) FILTER (WHERE v.evidence->>'venue'='ibkr'
         AND v.evidence->>'source'='activity_statement'
         AND v.evidence->>'orderIdentity'='unknown'
         AND v.evidence->>'commission'='reported'
         AND e.commission > 0 AND e.price > 0) AS evidenced_sales
FROM executions e JOIN portfolios p ON p.id=e.portfolio_id AND p.kind='paper'
JOIN orders o ON o.id=e.order_id AND o.portfolio_id=e.portfolio_id
LEFT JOIN execution_evidence v ON v.execution_id=e.id
WHERE e.symbol=:'sale_symbol' AND e.side='SELL'
  AND (e.ts AT TIME ZONE 'America/New_York')::date=:'sale_date'::date
GROUP BY o.source;

-- Do not limit the journal search to the weekend of the correction. Count reimports on later dates.
WITH repairs AS (
 SELECT e.portfolio_id, e.aggregate_id, e.payload AS r
 FROM events e JOIN portfolios p ON p.id=e.portfolio_id
 WHERE p.kind='paper' AND e.type='PaperStatementReconciled'
   AND e.payload->>'symbol'=:'sale_symbol' AND e.payload->>'cashAsOf'=:'cash_as_of'
), proof AS (
 SELECT r.*, x.id AS execution, v.evidence AS ev
 FROM repairs r
 LEFT JOIN executions x ON x.id=r.r->>'executionId' AND x.portfolio_id=r.portfolio_id
   AND x.order_id=r.r->>'orderId' AND x.symbol=:'sale_symbol' AND x.side='SELL'
 LEFT JOIN execution_evidence v ON v.execution_id=x.id
)
SELECT count(*) AS repair_events, count(DISTINCT execution) AS distinct_sales,
 count(*) FILTER (WHERE ev->>'statementSha256'=r->>'statementSha256'
   AND ev->>'correctionId'=aggregate_id AND ev->>'source'='activity_statement') AS linked_evidence,
 count(*) FILTER (WHERE r->>'source'='ibkr_statement'
   AND round((r->>'cashAfter')::numeric-(r->'before'->>'cash')::numeric,2)
   = (r->>'cashDeltaIncludingIncome')::numeric) AS consistent_cash_deltas,
 (SELECT count(*) FROM events e WHERE e.type='PortfolioAdjusted'
    AND e.payload->>'source'='ibkr_statement' AND e.payload->>'symbol'=:'income_symbol'
    AND e.payload->>'effectiveDate'=:'income_date'
    AND e.portfolio_id IN (SELECT portfolio_id FROM repairs)) AS distributions_all_dates,
 (SELECT count(*) FROM events e JOIN repairs t ON t.portfolio_id=e.portfolio_id
    AND t.aggregate_id=e.aggregate_id AND t.r->>'statementSha256'=e.payload->>'statementSha256'
    WHERE e.type='PortfolioAdjusted' AND e.payload->>'source'='ibkr_statement'
    AND (e.payload->>'cashDelta')::numeric=:'income_amount'::numeric) AS matched_distributions,
 (SELECT count(*) FROM events e JOIN repairs t ON t.portfolio_id=e.portfolio_id
    AND t.aggregate_id=e.payload->>'correctionId'
    WHERE e.type='DayAnchorShifted' AND e.payload->>'source'='ibkr_statement'
    AND (e.payload->>'cashDelta')::numeric=(t.r->>'cashDeltaIncludingIncome')::numeric) AS matched_anchors
FROM proof;

-- Global duplicate check within a book. No time filter or portfolio IDs in the output.
SELECT count(*) AS repeated_distribution_groups FROM (
 SELECT e.portfolio_id, COALESCE(NULLIF(e.payload->>'incomeKey',''),
        concat_ws('|','distribution',e.payload->>'effectiveDate',upper(trim(e.payload->>'symbol')),
                  upper(trim(coalesce(nullif(e.payload->>'currency',''),'USD'))),
                  trim_scale((e.payload->>'cashDelta')::numeric)::text)) AS income_identity
 FROM events e JOIN portfolios p ON p.id=e.portfolio_id
 WHERE p.kind='paper' AND e.type='PortfolioAdjusted' AND e.payload->>'source'='ibkr_statement'
   AND (nullif(e.payload->>'incomeKey','') IS NOT NULL OR
        (e.payload ?& ARRAY['statementSha256','effectiveDate','symbol','cashDelta']))
 GROUP BY 1,2 HAVING count(*)>1
) repeated;
ROLLBACK;
