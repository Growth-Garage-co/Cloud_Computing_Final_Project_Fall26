# Same OS and nginx package as the EC2 servers (Amazon Linux 2023).
FROM amazonlinux:2023
# The EC2 image already has findutils and hostname; the container image does not.
RUN dnf install -y nginx iproute-tc findutils hostname procps-ng && dnf clean all
COPY stubs/ /stubs/
COPY entrypoint.sh /entrypoint.sh
RUN chmod +x /stubs/* /entrypoint.sh
ENV PATH=/stubs:$PATH
ENTRYPOINT ["/entrypoint.sh"]
