-- Redshift only: load the CSVs uploaded by aws/deploy_redshift.py (simulator output, reference files, risk scores).
{% for t in ['partners', 'deliveries', 'events', 'defect_catalog', 'packaging_checks', 'launch_risk_scores'] %}
DELETE FROM {{ schema }}.{{ t }};
COPY {{ schema }}.{{ t }} FROM '{{ s3_prefix }}/{{ t }}.csv'
IAM_ROLE '{{ iam_role }}' CSV IGNOREHEADER 1 EMPTYASNULL TIMEFORMAT 'auto';
{% endfor %}
