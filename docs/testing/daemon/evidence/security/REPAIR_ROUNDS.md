# Security repair rounds

## SEC-031 join credential scope

Round 1 corrected recognition of a legitimate encoded join credential on ordinary HTTPS routes. The observed live behavior was 401 on all ten checked routes, while the contract requires 403 for an authenticated Join principal. The repair validates envelope type, issuer and scope and uses ordinary expiry, revocation and authorization guards. Hosted checks on 20 seeds confirmed the ten-route matrix on three voters, inverse denial and the remaining single use through successful enrollment. [Original observation](https://github.com/nabedra/container-apps/actions/runs/47724834763/job/146320580325) [Repair at ea97add](https://github.com/nabedra/container-apps/actions/runs/47726407293/job/146325598106)

## SEC-030 and SEC-034 custom grants

Round 1 implements the documented permission checks on three existing public surfaces. The baseline live API issued a viewer token, refused its declared pod read and accepted `bogus.read` as a role permission. The candidate authorizes known custom grants from the committed role and token snapshot, with expected app versions for request-dependent implicit child effects. The 20-seed integration test and route-only exec sensitivity check must run before accepting the repair. Stock authorization separates the runner's socket checks from the scoped product failure. [Live baseline](https://github.com/nabedra/container-apps/actions/runs/47736144338/job/146356545635) [Grant matrix](../../../../../plans/custom-role-authorization.md)
