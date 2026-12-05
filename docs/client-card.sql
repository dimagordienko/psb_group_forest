-- Run in the selected dataset schema. Bind INN as text in the backend.
SELECT s.inn, s.company, s.region, s.okved, e.id AS event_id,
       e.event_type, e.amount_rub, e.weight, e.basis, e.warning,
       e.map_status, e.reason, e.quote, n.id AS news_id,
       n.title, n.source, n.url, n.published, n.case_ref,
       CASE WHEN n.source LIKE 'eis-%' THEN 'structured_summary'
            WHEN length(trim(e.quote)) > 0 AND
                 (strpos(n.body,e.quote)>0 OR strpos(n.title,e.quote)>0)
            THEN 'text_match' ELSE 'needs_review' END AS evidence_kind,
       jsonb_agg(jsonb_build_object('trigger_id',s.id,'kind',s.kind,
                 'product',s.product,'rationale',s.rationale,
                 'priority',s.priority) ORDER BY s.priority DESC NULLS LAST,s.id) AS actions
FROM stream s JOIN events e ON e.id=s.event_id JOIN news n ON n.id=e.news_id
WHERE s.active=1 AND e.status='validated' AND s.inn=:'inn'
GROUP BY s.inn,s.company,s.region,s.okved,e.id,n.id
ORDER BY e.id DESC;
