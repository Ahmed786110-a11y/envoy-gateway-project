# Data API image
#
# Built FROM the Spark image of the existing cluster (Project 2's
# spark-etl-spark:3.5.9), which already contains Python 3.11, Java 17 and
# PySpark 3.5.9. This guarantees the driver in this service uses exactly the
# same Python and Spark versions as the cluster's executors, and avoids
# downloading the 318 MB PySpark package again.
FROM spark-etl-spark:3.5.9

USER root
RUN apt-get update \
 && apt-get install -y --no-install-recommends curl \
 && apt-get clean \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /service
COPY requirements.txt .
# pyspark==3.5.9 is already installed in the base image, so pip skips it.
# Long timeout and retries make the build survive a slow connection.
RUN pip install --no-cache-dir --default-timeout=120 --retries 10 -r requirements.txt

COPY app ./app

# Run as the unprivileged user (uid 50000) created in the base image
USER 50000
ENV PORT=8000 PYTHONUNBUFFERED=1

# Bound to 127.0.0.1 ONLY: the sidecar in the same pod is the only way in.
CMD ["sh", "-c", "exec uvicorn app.main:app --host 127.0.0.1 --port ${PORT}"]
