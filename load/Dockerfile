# Load generator image: hey (https://github.com/rakyll/hey)
# Built on the Data API image, which is already on this machine, so only the
# small hey package (a few MB) is downloaded.
FROM data-api:1.0
USER root
RUN apt-get update \
 && apt-get install -y --no-install-recommends hey \
 && apt-get clean \
 && rm -rf /var/lib/apt/lists/*
USER 50000
ENTRYPOINT ["hey"]
