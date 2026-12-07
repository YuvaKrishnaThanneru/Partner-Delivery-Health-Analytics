{% macro hours(a, b) %}((EXTRACT(EPOCH FROM {{ b }}) - EXTRACT(EPOCH FROM {{ a }})) / 3600.0){% endmacro %}
