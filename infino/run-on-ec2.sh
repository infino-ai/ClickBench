#!/bin/bash
# Launch one ClickBench run of infino (or of ClickHouse, to compare against) on
# a fresh EC2 VM, results to your own S3.
#
# The repository's run-benchmark.sh sends the run's logs to the public
# ClickBench sink. This script prepares the machine the same way (Ubuntu 24.04,
# 500 GB gp2, 16 GB swap, earlyoom) but uploads the log, result.csv and the
# cloud-init output to an S3 prefix you name, for runs that are not meant to be
# published. After the benchmark it runs every query once more and keeps each
# full result under answers/ (ci/answers-pass.sh). In clickhouse mode it also
# records how ClickHouse answers each query under diagnose/
# (ci/clickhouse-diagnose.sh).
#
# Required:
#   RESULTS_S3        s3://bucket/prefix; the run lands in $RESULTS_S3/<run id>/
#   INSTANCE_PROFILE  instance profile allowed to s3:PutObject there (add
#                     AmazonSSMManagedInstanceCore to inspect a failed run)
# Optional:
#   SYSTEM            infino (default) or clickhouse: the upstream clickhouse/
#                     setup, unchanged; INFINO_REPO and INFINO_BRANCH are ignored
#   INFINO_REPO       GitHub owner/name of the engine to build (default infino-ai/infino)
#   INFINO_BRANCH     branch of it to build; its latest commit is used (default main)
#   machine           EC2 instance type (default c6a.4xlarge)
#   repo, branch      ClickBench repository and branch to run
#                     (default infino-ai/ClickBench, infino-dev)
#   RUN_ID            name of the run's S3 folder (default: time, machine, engine branch)
#   DONE_PARAM        SSM parameter the VM sets to "ok" or "error" when it is done,
#                     for a caller that waits on it (the instance profile needs
#                     ssm:PutParameter on it)
#
# Prints instance_id=<id> and results=<s3 folder>, one per line.
#
# Uses the AWS CLI's usual profile and region settings. The VM terminates
# itself after a successful run. A failed run stays up for inspection over SSM
# until its 12-hour deadline, so terminate it yourself once you are done.
set -euo pipefail

: "${RESULTS_S3:?set RESULTS_S3=s3://bucket/prefix}"
: "${INSTANCE_PROFILE:?set INSTANCE_PROFILE to an instance profile name}"
machine=${machine:-c6a.4xlarge}
system=${SYSTEM:-infino}
case "$system" in infino|clickhouse) ;; *) echo "SYSTEM must be infino or clickhouse" >&2; exit 2 ;; esac
repo=${repo:-infino-ai/ClickBench}
branch=${branch:-infino-dev}
infino_repo=${INFINO_REPO:-infino-ai/infino}
infino_branch=${INFINO_BRANCH:-main}

if [ "$system" = infino ]; then
    what=$(printf '%s' "${infino_repo%%/*}-${infino_branch}" | tr -c 'A-Za-z0-9._-' '-')
else
    what=$system
fi
run_id=${RUN_ID:-"$(date -u +%Y%m%dT%H%M%SZ)-${machine}-${what}"}
dest="${RESULTS_S3%/}/${run_id}"

# Graviton families carry a "g" after the generation digit (c8g, m8gd, c7gn); read the
# architecture from the name so the caller needs no ec2:DescribeInstanceTypes.
if [[ "${machine%%.*}" =~ [0-9][a-z]*g ]]; then arch=arm64; else arch=x86_64; fi
ami=$(aws ec2 describe-images --owners amazon \
    --filters "Name=name,Values=ubuntu/images/hvm-ssd-gp3/ubuntu-noble-24.04*" \
              "Name=architecture,Values=${arch}" "Name=state,Values=available" \
    --query 'sort_by(Images, &CreationDate)[-1].ImageId' --output text)
case "$arch" in
    arm64) awscli_arch=aarch64 ;;
    *)     awscli_arch=x86_64 ;;
esac

# The VM's AWS CLI calls (S3 upload, done signal) go to the region it is launched in.
region=${AWS_REGION:-${AWS_DEFAULT_REGION:-$(aws configure get region 2>/dev/null || true)}}
: "${region:?set AWS_REGION}"

user_data=$(mktemp)
trap 'rm -f "$user_data"' EXIT
cat > "$user_data" <<EOF
#!/bin/bash -x
DEST=${dest}
export AWS_DEFAULT_REGION=${region}
shutdown -P "+720"
SYS=/ClickBench/${system}
upload() {
    aws s3 cp \$SYS/log \$DEST/log
    aws s3 cp \$SYS/result.csv \$DEST/result.csv
    aws s3 cp /var/log/cloud-init-output.log \$DEST/cloud-init-output.log
    [ -d /answers ] && aws s3 cp --recursive --quiet /answers \$DEST/answers
    [ -d /diagnose ] && aws s3 cp --recursive --quiet /diagnose \$DEST/diagnose
    true
}
# Stay up on failure for inspection; the +720 deadline still ends the VM.
signal() { [ -n "${DONE_PARAM:-}" ] && aws ssm put-parameter --overwrite --type String --name '${DONE_PARAM:-}' --value "\$1"; true; }
trap 'upload; if [ -f \$SYS/.done ]; then signal ok; shutdown now; else signal error; fi' EXIT
export HOME=/root
fallocate -l 16G /swapfile && chmod 600 /swapfile && mkswap /swapfile && swapon /swapfile
# Skip the background inode-table zeroing that eats the gp2 burst budget.
mount -o remount,noinit_itable /
export DEBIAN_FRONTEND=noninteractive
apt-get update -y
apt-get install -y wget curl git jq earlyoom unzip
systemctl enable --now earlyoom
curl -sSf https://awscli.amazonaws.com/awscli-exe-linux-${awscli_arch}.zip -o /tmp/awscli.zip
unzip -q /tmp/awscli.zip -d /tmp && /tmp/aws/install
cd / && git clone --depth 1 https://github.com/${repo}.git --branch ${branch} ClickBench
cd \$SYS
echo "System name: \$(jq -r .system template.json)" | tee -a log
echo "Disk usage before: \$(df -B1 / | tail -n1 | awk '{print \$3}')" | tee -a log
export INFINO_REPO='${infino_repo}' INFINO_BRANCH='${infino_branch}'
timeout 36000 ./benchmark.sh 2>&1 | tee -a log
echo "Disk usage after: \$(df -B1 / | tail -n1 | awk '{print \$3}')" | tee -a log
echo "Machine: ${machine}" | tee -a log
echo "Total time: \$SECONDS" | tee -a log
# Answers (and, for ClickHouse, the diagnosis) come after the timed run, so
# they cannot change its numbers.
/ClickBench/infino/ci/answers-pass.sh \$SYS /answers 2>&1 | tee -a log
[ "${system}" = clickhouse ] && /ClickBench/infino/ci/clickhouse-diagnose.sh /ClickBench /diagnose 2>&1 | tee -a log
# A run counts as done when it produced timings; a failed build or load leaves none.
[ -s result.csv ] && touch .done
EOF

instance=$(aws ec2 run-instances --image-id "$ami" --instance-type "$machine" \
    --iam-instance-profile "Name=${INSTANCE_PROFILE}" \
    --block-device-mappings 'DeviceName=/dev/sda1,Ebs={DeleteOnTermination=true,VolumeSize=500,VolumeType=gp2}' \
    --instance-initiated-shutdown-behavior terminate \
    --user-data "file://${user_data}" \
    --tag-specifications "ResourceType=instance,Tags=[{Key=Name,Value=clickbench-${system}},{Key=run-id,Value=${run_id}},{Key=infino-branch,Value=${infino_repo}:${infino_branch}}]" \
    --query 'Instances[0].InstanceId' --output text)

echo "instance_id=${instance}"
echo "results=${dest}/"
