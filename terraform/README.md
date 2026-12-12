# AWS infrastructure

Terraform for the FaceGate lab: a VPC, a Jenkins instance, an EKS cluster, an ECR repository, and an S3 backend for state.

## What it creates

- A VPC across two Availability Zones: two public subnets, two private subnets, an internet gateway, one NAT gateway, route tables, and a network ACL for each subnet group.
- An interface VPC endpoint for the EC2 API in the first private subnet.
- A Jenkins EC2 instance in the first public subnet, with a security group, an SSM instance role, ECR push permissions, and a 30 GB gp3 root volume.
- An EKS cluster with a managed node group of three `t3.small` workers in the private subnets, scaling between two and three.
- The VPC CNI add-on with network policy enforcement, plus kube-proxy, CoreDNS, and the EBS CSI driver with its IAM role.
- An IAM role for the AWS Load Balancer Controller. The controller itself is not installed by this configuration.
- A private ECR repository with scan on push and a 30-image lifecycle policy.
- An S3 backend with encryption and native state locking.

## Requirements

- Terraform 1.11 or later. `backend.tf` uses `use_lockfile` for state locking, which is stable from 1.11 and experimental in 1.10.
- AWS credentials that can create the resources above.
- An S3 bucket for state. The name and key are set in `backend.tf`, and the bucket is not created here. Turn on versioning, and give the caller read, write, and delete on the state object and on its `.tflock` lock file.
- An EC2 key pair in the region if you want SSH. Without one, use Session Manager.

If `terraform init` returns `403 Forbidden`, the identity cannot reach the bucket. Fix the IAM permissions instead of switching to local state.

## Deploy

```shell
cp terraform.tfvars.example terraform.tfvars
# fill in the values
terraform init
terraform fmt -recursive
terraform validate
terraform plan
terraform apply
```

`terraform.tfvars` is gitignored, so the real addresses stay out of the repository. The example file lists the variables you have to set, with a comment on each, plus a few optional overrides.

Two variables control access, and both must stay narrow:

- `jenkins_admin_cidr`: the only address allowed to reach Jenkins on 8080 and 22. Use your own address as a `/32`.
- `eks_public_access_cidrs`: the addresses allowed to reach the public Kubernetes API endpoint. It is separate from `jenkins_admin_cidr` on purpose, so opening one door does not open the other.

Do not set either one to `0.0.0.0/0`.

The Jenkins instance has no `user_data`. It carries the `AnsibleGroup=jenkins` tag for a dynamic inventory, but the playbook is not in this repository yet, so configure the instance by hand or through Session Manager after apply.

Point kubectl at the cluster:

```shell
aws eks update-kubeconfig --region us-east-1 --name eks
```

Replace the region and the cluster name if you changed `aws_region` or `cluster_name`.

## Cost

None of this is free tier. The EKS control plane is $0.10 per cluster hour and the NAT gateway about $0.045 per hour, so roughly $105 a month together before any node, whether or not anything is running. On top of that come the three worker nodes, the Jenkins instance, the EBS volume, and the VPC endpoint. Run `terraform destroy` when the lab is not in use, and empty the ECR repository first, because it refuses to delete a repository that still holds images.

Keep `kubernetes_version` on a version that is still in standard support. Once a version passes its standard support end date, the cluster bills at the extended support rate.

## Files

```
main.tf        modules wired together
variables.tf   inputs
outputs.tf     values printed after apply
provider.tf    provider and version constraints
backend.tf     S3 state and locking
models/vpc     network
models/server  Jenkins instance and its IAM
models/eks     cluster, node group, add-ons, IAM roles
models/ecr     image repository
```
