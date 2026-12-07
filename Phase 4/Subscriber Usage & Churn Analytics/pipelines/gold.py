import dlt
from pyspark.sql import functions as F

# 1. GOLD CHURN SUMMARY
@dlt.materialized_view(name="gold_churn_summary")
def gold_churn_summary():
    subs = dlt.read("silver_subscribers")
    plans = dlt.read("silver_plans")

    return (
        subs.join(plans, on="plan_id", how="left")
        .withColumn("plan_type", F.coalesce(F.col("plan_type"), F.lit("UNKNOWN")))
        .withColumn("plan_name", F.coalesce(F.col("plan_name"), F.lit("UNKNOWN")))
        .groupBy("region", "plan_type", "plan_name")
        .agg(
            F.count("*").alias("total_subscribers"),
            F.sum(F.when(F.col("subscriber_status") == "ACTIVE", 1).otherwise(0)).alias("active_subscribers"),
            F.sum(F.when(F.col("subscriber_status") == "CHURNED", 1).otherwise(0)).alias("churned_subscribers"),
            F.sum(F.when((F.col("subscriber_status") == "CHURNED") & (F.col("churn_reason") == "PRICE"), 1).otherwise(0)).alias("churned_by_price"),
            F.sum(F.when((F.col("subscriber_status") == "CHURNED") & (F.col("churn_reason") == "NETWORK_QUALITY"), 1).otherwise(0)).alias("churned_by_network"),
            F.sum(F.when((F.col("subscriber_status") == "CHURNED") & (F.col("churn_reason") == "COMPETITOR_OFFER"), 1).otherwise(0)).alias("churned_by_competitor"),
            F.sum(F.when((F.col("subscriber_status") == "CHURNED") & (F.col("churn_reason") == "POOR_SERVICE"), 1).otherwise(0)).alias("churned_by_service"),
            F.sum(F.when((F.col("subscriber_status") == "CHURNED") & (F.col("churn_reason") == "RELOCATION"), 1).otherwise(0)).alias("churned_by_relocation"),
        )
        .withColumn(
            "churn_rate_percentage",
            F.when(F.col("total_subscribers") > 0, F.round((F.col("churned_subscribers") / F.col("total_subscribers")) * 100, 2)).otherwise(0.0)
        )
    )

# 2. GOLD USAGE SUMMARY
@dlt.materialized_view(name="gold_usage_summary")
def gold_usage_summary():
    usage = dlt.read("silver_usage")
    subs_u = dlt.read("silver_subscribers").select("subscriber_id", "region", "plan_id")
    plans_u = dlt.read("silver_plans").select("plan_id", "plan_type")

    return (
        usage.join(subs_u, on="subscriber_id", how="left")
        .join(plans_u, on="plan_id", how="left")
        .withColumn("region", F.coalesce(F.col("region"), F.lit("UNKNOWN")))
        .withColumn("plan_type", F.coalesce(F.col("plan_type"), F.lit("UNKNOWN")))
        .groupBy("usage_month", "region", "plan_type")
        .agg(
            F.count("*").alias("usage_subscribers"),
            F.round(F.sum("data_used_gb"), 2).alias("total_data_gb"),
            F.sum("voice_minutes").alias("total_voice_minutes"),
            F.sum("sms_count").alias("total_sms"),
            F.sum("dropped_calls").alias("total_dropped_calls"),
            F.round(F.sum("bill_amount"), 2).alias("total_revenue"),
        )
        .withColumn("avg_revenue_per_subscriber", F.when(F.col("usage_subscribers") > 0, F.round(F.col("total_revenue") / F.col("usage_subscribers"), 2)).otherwise(0.0))
        .withColumn("avg_data_gb_per_subscriber", F.when(F.col("usage_subscribers") > 0, F.round(F.col("total_data_gb") / F.col("usage_subscribers"), 2)).otherwise(0.0))
    )

# 3. GOLD TICKET SUMMARY
@dlt.materialized_view(name="gold_ticket_summary")
def gold_ticket_summary():
    tickets = dlt.read("silver_tickets")
    subs_t = dlt.read("silver_subscribers").select("subscriber_id", "region")

    return (
        tickets.join(subs_t, on="subscriber_id", how="left")
        .withColumn("region", F.coalesce(F.col("region"), F.lit("UNKNOWN")))
        .withColumn("created_month", F.trunc(F.col("created_date"), "MM"))
        .groupBy("created_month", "region", "category")
        .agg(
            F.count("*").alias("total_tickets"),
            F.countDistinct("subscriber_id").alias("subscribers_with_tickets"),
            F.sum(F.when(F.col("ticket_status") == "RESOLVED", 1).otherwise(0)).alias("resolved_tickets"),
            F.sum(F.when(F.col("ticket_status") == "OPEN", 1).otherwise(0)).alias("open_tickets"),
            F.sum(F.when(F.col("ticket_status") == "ESCALATED", 1).otherwise(0)).alias("escalated_tickets"),
            F.sum(F.when(F.col("priority") == "HIGH", 1).otherwise(0)).alias("high_priority_tickets"),
            F.round(F.sum(F.when(F.col("ticket_status") == "RESOLVED", F.col("resolution_hours")).otherwise(0.0)), 2).alias("total_resolution_hours"),
        )
        .withColumn("avg_resolution_hours", F.when(F.col("resolved_tickets") > 0, F.round(F.col("total_resolution_hours") / F.col("resolved_tickets"), 2)).otherwise(0.0))
    )

# 4. GOLD CHURN DRIVERS
@dlt.materialized_view(name="gold_churn_drivers")
def gold_churn_drivers():
    subs = dlt.read("silver_subscribers")
    plans_u = dlt.read("silver_plans").select("plan_id", "plan_type")
    usage = dlt.read("silver_usage")
    tickets = dlt.read("silver_tickets")

    usage_per_sub = usage.groupBy("subscriber_id").agg(
        F.avg("dropped_calls").alias("avg_dropped_calls"),
        F.avg("bill_amount").alias("avg_monthly_bill"),
    )
    tickets_per_sub = tickets.groupBy("subscriber_id").agg(
        F.count("*").alias("ticket_count"),
        F.sum(F.when(F.col("ticket_status").isin("OPEN", "ESCALATED"), 1).otherwise(0)).alias("unresolved_tickets"),
    )

    return (
        subs.join(plans_u, on="plan_id", how="left")
        .join(usage_per_sub, on="subscriber_id", how="left")
        .join(tickets_per_sub, on="subscriber_id", how="left")
        .withColumn("plan_type", F.coalesce(F.col("plan_type"), F.lit("UNKNOWN")))
        .withColumn("ticket_count", F.coalesce(F.col("ticket_count"), F.lit(0)))
        .withColumn("unresolved_tickets", F.coalesce(F.col("unresolved_tickets"), F.lit(0)))
        .withColumn(
            "ticket_band",
            F.when(F.col("ticket_count") == 0, F.lit("NO_TICKETS"))
            .when(F.col("ticket_count").between(1, 2), F.lit("1_TO_2_TICKETS"))
            .otherwise(F.lit("3_OR_MORE_TICKETS"))
        )
        .withColumn(
            "network_band",
            F.when(F.col("avg_dropped_calls").isNull(), F.lit("NO_USAGE"))
            .when(F.col("avg_dropped_calls") <= 2, F.lit("GOOD"))
            .when(F.col("avg_dropped_calls") <= 4, F.lit("FAIR"))
            .otherwise(F.lit("POOR"))
        )
        .groupBy("plan_type", "ticket_band", "network_band")
        .agg(
            F.count("*").alias("total_subscribers"),
            F.sum(F.when(F.col("subscriber_status") == "CHURNED", 1).otherwise(0)).alias("churned_subscribers"),
            F.sum("unresolved_tickets").alias("unresolved_tickets"),
            F.round(F.avg("avg_monthly_bill"), 2).alias("avg_monthly_bill"),
        )
        .withColumn("churn_rate_percentage", F.when(F.col("total_subscribers") > 0, F.round((F.col("churned_subscribers") / F.col("total_subscribers")) * 100, 2)).otherwise(0.0))
    )
