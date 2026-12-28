-- Turns Google's detailed billing export into the billing.csv this tool reads.
-- Replace the table name and the dates. Use the last 30 full days.
-- All amounts come out in US dollars, whatever currency the account is billed in.
SELECT
  DATE(usage_start_time) AS usage_date,
  IFNULL(project.id, '') AS project_id,
  service.description AS service,
  sku.description AS sku,
  IFNULL(resource.name, '') AS resource_name,
  SUM(cost / currency_conversion_rate) AS cost,
  SUM(IFNULL((SELECT SUM(c.amount) FROM UNNEST(credits) AS c
              WHERE c.type = 'SUSTAINED_USAGE_DISCOUNT'), 0) / currency_conversion_rate) AS sustained_use_credit,
  -- Free-trial and promotional credits run out, so they are left out on purpose.
  SUM(IFNULL((SELECT SUM(c.amount) FROM UNNEST(credits) AS c
              WHERE c.type NOT IN ('SUSTAINED_USAGE_DISCOUNT', 'PROMOTION')), 0) / currency_conversion_rate) AS other_credits,
  -- Commitments show up as a credit on older setups and as a lower price on newer ones.
  SUM(IF(consumption_model.applied_subscription_instance_id IS NOT NULL
         OR EXISTS (SELECT 1 FROM UNNEST(credits) AS c
                    WHERE c.type IN ('COMMITTED_USAGE_DISCOUNT', 'COMMITTED_USAGE_DISCOUNT_DOLLAR_BASE')),
         cost / currency_conversion_rate, 0)) AS cost_on_commitment
FROM `BILLING_PROJECT.DATASET.gcp_billing_export_resource_v1_XXXXXX_XXXXXX_XXXXXX`
WHERE DATE(usage_start_time) BETWEEN '2026-11-01' AND '2026-11-30'
  AND cost_type = 'regular'  -- leaves out tax and adjustments
GROUP BY usage_date, project_id, service, sku, resource_name
ORDER BY usage_date, service
