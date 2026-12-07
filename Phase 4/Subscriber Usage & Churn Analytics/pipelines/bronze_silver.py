import dlt
from pyspark.sql import functions as F
from pyspark.sql.window import Window

SOURCE_PATH = "/Volumes/telecom_catalog/telecom_schema/landing/"

# ==============================================================================
# HELPER FUNCTIONS
# ==============================================================================

def read_csv(file_name: str):
    return (
        spark.readStream.format("cloudFiles")
        .option("cloudFiles.format", "csv")
        .option("header", "true")
        .option("inferColumnTypes", "false")
        .option("pathGlobFilter", file_name)
        .load(SOURCE_PATH)
    )

def add_bronze_metadata(df):
    return (
        df.withColumn("ingestion_timestamp", F.current_timestamp())
        .withColumn("source_file_name", F.col("_metadata.file_path"))
    )

def clean_text(df, cols):
    for c in cols:
        df = df.withColumn(c, F.trim(F.col(c)))
    return df

def to_date_safe(col_name: str, fmt: str = "yyyy-MM-dd"):
    return F.try_to_date(F.col(col_name), fmt)

def to_timestamp_safe(col_name: str, fmt: str = "yyyy-MM-dd HH:mm:ss"):
    return F.try_to_timestamp(F.col(col_name), fmt)

def to_number_safe(col_name: str, target_type: str):
    return F.col(col_name).try_cast(target_type)

def add_duplicate_rule(df, key_col: str):
    w = Window.partitionBy(key_col)
    return df.withColumn(
        "duplicate_count",
        F.when(F.col(key_col).isNull() | (F.col(key_col) == ""), F.lit(1)).otherwise(F.count("*").over(w))
    )

def add_validation(df, rules: list):
    reason_exprs = [
        F.when(cond, F.lit(code)).otherwise(F.lit(None))
        for cond, code in rules
    ]
    df = df.withColumn("validation_reason", F.concat_ws("; ", *reason_exprs))
    df = df.withColumn(
        "record_status",
        F.when(F.col("validation_reason") == "", F.lit("VALID")).otherwise(F.lit("REJECTED"))
    )
    return df.drop("duplicate_count")

def add_rejection_metadata(df):
    return df.withColumn("rejected_timestamp", F.current_timestamp())


# ==============================================================================
# BRONZE LAYER: RAW INGESTION
# ==============================================================================

@dlt.table(name="bronze_plans", comment="Raw plans data")
def bronze_plans():
    return add_bronze_metadata(read_csv("plans.csv"))

@dlt.table(name="bronze_subscribers", comment="Raw subscribers data")
def bronze_subscribers():
    return add_bronze_metadata(read_csv("subscribers.csv"))

@dlt.table(name="bronze_usage", comment="Raw monthly usage data")
def bronze_usage():
    return add_bronze_metadata(read_csv("usage.csv"))

@dlt.table(name="bronze_tickets", comment="Raw customer support tickets data")
def bronze_tickets():
    return add_bronze_metadata(read_csv("tickets.csv"))


# ==============================================================================
# SILVER LAYER: CLEANSING & VALIDATION
# ==============================================================================

# --- 1. PLANS ---
@dlt.materialized_view(name="silver_plans_validated")
def silver_plans_validated():
    df = dlt.read("bronze_plans")
    df = clean_text(df, ["plan_id", "plan_name", "plan_type", "monthly_fee", "data_limit_gb", "voice_limit_minutes", "contract_months"])
    df = (
        df.withColumn("plan_name", F.initcap(F.col("plan_name")))
        .withColumn("plan_type", F.upper(F.col("plan_type")))
        .withColumn("monthly_fee", to_number_safe("monthly_fee", "double"))
        .withColumn("data_limit_gb", to_number_safe("data_limit_gb", "double"))
        .withColumn("voice_limit_minutes", to_number_safe("voice_limit_minutes", "int"))
        .withColumn("contract_months", to_number_safe("contract_months", "int"))
    )
    df = add_duplicate_rule(df, "plan_id")

    rules = [
        (F.col("plan_id").isNull() | (F.col("plan_id") == ""), "MISSING_PLAN_ID"),
        (F.col("plan_name").isNull() | (F.col("plan_name") == ""), "MISSING_PLAN_NAME"),
        (~F.col("plan_type").isin("PREPAID", "POSTPAID") | F.col("plan_type").isNull(), "INVALID_PLAN_TYPE"),
        (F.col("monthly_fee").isNull() | (F.col("monthly_fee") <= 0), "INVALID_MONTHLY_FEE"),
        (F.col("data_limit_gb").isNull() | (F.col("data_limit_gb") <= 0), "INVALID_DATA_LIMIT"),
        (F.col("voice_limit_minutes").isNull() | (F.col("voice_limit_minutes") < 0), "INVALID_VOICE_LIMIT"),
        (F.col("contract_months").isNull() | (F.col("contract_months") < 0), "INVALID_CONTRACT_MONTHS"),
        (F.col("duplicate_count") > 1, "DUPLICATE_PLAN_ID"),
    ]
    return add_validation(df, rules)

@dlt.materialized_view(name="silver_plans")
def silver_plans():
    return dlt.read("silver_plans_validated").filter(F.col("record_status") == "VALID").drop("validation_reason", "record_status")

@dlt.materialized_view(name="silver_plans_rejected")
def silver_plans_rejected():
    return add_rejection_metadata(dlt.read("silver_plans_validated").filter(F.col("record_status") == "REJECTED"))


# --- 2. SUBSCRIBERS ---
@dlt.materialized_view(name="silver_subscribers_validated")
def silver_subscribers_validated():
    df = dlt.read("bronze_subscribers")
    df = clean_text(df, ["subscriber_id", "subscriber_name", "gender", "region", "plan_id", "activation_date", "subscriber_status", "churn_date", "churn_reason"])
    df = (
        df.withColumn("subscriber_name", F.initcap(F.col("subscriber_name")))
        .withColumn("region", F.initcap(F.col("region")))
        .withColumn("gender", F.upper(F.col("gender")))
        .withColumn("subscriber_status", F.upper(F.col("subscriber_status")))
        .withColumn("churn_reason", F.when(F.col("churn_reason") == "", F.lit(None)).otherwise(F.upper(F.col("churn_reason"))))
        .withColumn("raw_churn_date", F.col("churn_date"))
        .withColumn("activation_date", to_date_safe("activation_date"))
        .withColumn("churn_date", to_date_safe("churn_date"))
    )
    df = add_duplicate_rule(df, "subscriber_id")

    valid_reasons = ["PRICE", "NETWORK_QUALITY", "COMPETITOR_OFFER", "POOR_SERVICE", "RELOCATION"]
    churn_mismatch = (
        ((F.col("subscriber_status") == "CHURNED") & (F.col("churn_date").isNull() | (F.col("churn_date") < F.col("activation_date"))))
        | ((F.col("subscriber_status") == "ACTIVE") & (F.col("raw_churn_date").isNotNull() & (F.col("raw_churn_date") != "")))

        | (~F.col("subscriber_status").isin("ACTIVE", "CHURNED") | F.col("subscriber_status").isNull())
    )

    rules = [
        (F.col("subscriber_id").isNull() | (F.col("subscriber_id") == ""), "MISSING_SUBSCRIBER_ID"),
        (F.col("subscriber_name").isNull() | (F.col("subscriber_name") == ""), "MISSING_SUBSCRIBER_NAME"),
        (~F.col("gender").isin("MALE", "FEMALE", "OTHER") | F.col("gender").isNull(), "INVALID_GENDER"),
        (F.col("region").isNull() | (F.col("region") == ""), "MISSING_REGION"),
        (F.col("plan_id").isNull() | (F.col("plan_id") == ""), "MISSING_PLAN_ID"),
        (F.col("activation_date").isNull() | (F.col("activation_date") > F.current_date()), "INVALID_ACTIVATION_DATE"),
        (~F.col("subscriber_status").isin("ACTIVE", "CHURNED") | F.col("subscriber_status").isNull(), "INVALID_SUBSCRIBER_STATUS"),
        (churn_mismatch, "CHURN_STATUS_MISMATCH"),
        (F.col("churn_reason").isNotNull() & (~F.col("churn_reason").isin(*valid_reasons)), "INVALID_CHURN_REASON"),
        (F.col("duplicate_count") > 1, "DUPLICATE_SUBSCRIBER_ID"),
    ]
    return add_validation(df, rules).drop("raw_churn_date")

@dlt.materialized_view(name="silver_subscribers")
def silver_subscribers():
    return dlt.read("silver_subscribers_validated").filter(F.col("record_status") == "VALID").drop("validation_reason", "record_status")

@dlt.materialized_view(name="silver_subscribers_rejected")
def silver_subscribers_rejected():
    return add_rejection_metadata(dlt.read("silver_subscribers_validated").filter(F.col("record_status") == "REJECTED"))


# --- 3. USAGE ---
@dlt.materialized_view(name="silver_usage_validated")
def silver_usage_validated():
    df = dlt.read("bronze_usage")
    df = clean_text(df, ["usage_id", "subscriber_id", "usage_month", "data_used_gb", "voice_minutes", "sms_count", "dropped_calls", "bill_amount"])
    df = (
        df.withColumn("usage_month", to_date_safe("usage_month"))
        .withColumn("data_used_gb", to_number_safe("data_used_gb", "double"))
        .withColumn("voice_minutes", to_number_safe("voice_minutes", "int"))
        .withColumn("sms_count", to_number_safe("sms_count", "int"))
        .withColumn("dropped_calls", to_number_safe("dropped_calls", "int"))
        .withColumn("bill_amount", to_number_safe("bill_amount", "double"))
    )
    df = add_duplicate_rule(df, "usage_id")

    rules = [
        (F.col("usage_id").isNull() | (F.col("usage_id") == ""), "MISSING_USAGE_ID"),
        (F.col("subscriber_id").isNull() | (F.col("subscriber_id") == ""), "MISSING_SUBSCRIBER_ID"),
        (F.col("usage_month").isNull(), "INVALID_USAGE_MONTH"),
        (F.col("data_used_gb").isNull() | (F.col("data_used_gb") < 0), "INVALID_DATA_USED"),
        (F.col("voice_minutes").isNull() | (F.col("voice_minutes") < 0), "INVALID_VOICE_MINUTES"),
        (F.col("sms_count").isNull() | (F.col("sms_count") < 0), "INVALID_SMS_COUNT"),
        (F.col("dropped_calls").isNull() | (F.col("dropped_calls") < 0), "INVALID_DROPPED_CALLS"),
        (F.col("bill_amount").isNull() | (F.col("bill_amount") < 0), "INVALID_BILL_AMOUNT"),
        (F.col("duplicate_count") > 1, "DUPLICATE_USAGE_ID"),
    ]
    return add_validation(df, rules)

@dlt.materialized_view(name="silver_usage")
def silver_usage():
    return dlt.read("silver_usage_validated").filter(F.col("record_status") == "VALID").drop("validation_reason", "record_status")

@dlt.materialized_view(name="silver_usage_rejected")
def silver_usage_rejected():
    return add_rejection_metadata(dlt.read("silver_usage_validated").filter(F.col("record_status") == "REJECTED"))


# --- 4. TICKETS ---
@dlt.materialized_view(name="silver_tickets_validated")
def silver_tickets_validated():
    df = dlt.read("bronze_tickets")
    df = clean_text(df, ["ticket_id", "subscriber_id", "created_date", "category", "priority", "ticket_status", "resolution_hours"])
    df = (
        df.withColumn("category", F.upper(F.col("category")))
        .withColumn("priority", F.upper(F.col("priority")))
        .withColumn("ticket_status", F.upper(F.col("ticket_status")))
        .withColumn("raw_resolution_hours", F.col("resolution_hours"))
        .withColumn("created_date", to_date_safe("created_date"))
        .withColumn("resolution_hours", to_number_safe("resolution_hours", "double"))
    )
    df = add_duplicate_rule(df, "ticket_id")

    ticket_mismatch = (
        ((F.col("ticket_status") == "RESOLVED") & (F.col("resolution_hours").isNull() | (F.col("resolution_hours") < 0)))
        | (F.col("ticket_status").isin("OPEN", "ESCALATED") & (F.col("raw_resolution_hours").isNotNull() & (F.col("raw_resolution_hours") != "")))

        | (~F.col("ticket_status").isin("OPEN", "RESOLVED", "ESCALATED") | F.col("ticket_status").isNull())
    )

    rules = [
        (F.col("ticket_id").isNull() | (F.col("ticket_id") == ""), "MISSING_TICKET_ID"),
        (F.col("subscriber_id").isNull() | (F.col("subscriber_id") == ""), "MISSING_SUBSCRIBER_ID"),
        (F.col("created_date").isNull() | (F.col("created_date") > F.current_date()), "INVALID_CREATED_DATE"),
        (~F.col("category").isin("BILLING", "NETWORK", "DEVICE", "PLAN_CHANGE", "OTHER") | F.col("category").isNull(), "INVALID_CATEGORY"),
        (~F.col("priority").isin("LOW", "MEDIUM", "HIGH") | F.col("priority").isNull(), "INVALID_PRIORITY"),
        (~F.col("ticket_status").isin("OPEN", "RESOLVED", "ESCALATED") | F.col("ticket_status").isNull(), "INVALID_TICKET_STATUS"),
        (ticket_mismatch, "TICKET_STATUS_MISMATCH"),
        (F.col("duplicate_count") > 1, "DUPLICATE_TICKET_ID"),
    ]
    return add_validation(df, rules).drop("raw_resolution_hours")

@dlt.materialized_view(name="silver_tickets")
def silver_tickets():
    return dlt.read("silver_tickets_validated").filter(F.col("record_status") == "VALID").drop("validation_reason", "record_status")

@dlt.materialized_view(name="silver_tickets_rejected")
def silver_tickets_rejected():
    return add_rejection_metadata(dlt.read("silver_tickets_validated").filter(F.col("record_status") == "REJECTED"))
