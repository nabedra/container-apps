use nabedra_container_apps::{machine::view::{merge,Merged},types::*};
fn delta(from:u64,to:u64)->ViewDelta {
    ViewDelta { from,to,full:None,upsert_allocations:vec![],removed_allocations:vec![],upsert_secrets:vec![],record:None,registries:None,endpoints:None,connections:None,routes:None,peers:None,sections:None,endpoints_at:0,upsert_endpoints:vec![],removed_endpoints:vec![],endpoints_digest:None }
}
fn main(){
 let machine=MachineId(1); let id=InstanceId::new("fixture","work",0);
 let a=ViewAllocation { record:AllocationRecord {instance:id.clone(),machine,generation:1,state:AllocationState::Active,status:CommittedStatus::Ready,cpu_milli:20,memory_bytes:32,digest:ImageDigest("sha256:fixture".into()),ip:"100.64.0.2".parse().unwrap(),changed_at:99,allocated_at:99},app_env:Default::default(),app_secrets:Default::default(),pod:Pod::default(),volumes:vec![],secret_versions:Default::default(),job:None };
 let mut v=View {machine,cursor:100,settings:ClusterSettings {id:"00000000-0000-4000-8000-000000000001".parse().unwrap(),name:"fixture".into(),pod_cidr:"100.64.0.0/10".parse().unwrap(),machine_prefix:24},record:MachineRecord {id:machine,install_id:"00000000-0000-4000-8000-000000000002".parse().unwrap(),info:MachineInfo {hostname:"fixture".into(),addresses:vec![],advertise:"127.0.0.1:7400".parse().unwrap(),architecture:"x86_64".into(),operating_system:"linux".into(),daemon_version:"fixture".into(),capacity:Default::default(),allocatable:Default::default(),labels:Default::default(),cell:None,ingress:false},state:OperationalState::Active,reachable:true,joined:true,token:None,block:"100.64.0.0/24".parse().unwrap(),changed_at:1},allocations:vec![a.clone()],secrets:vec![],registries:vec![],endpoints:vec![],connections:vec![],routes:vec![],peers:vec![],extra:Default::default(),endpoints_at:0,endpoints_digest:0,sections_hash:0,reach_hash:0};
 let old_full=v.clone();
 let mut release=delta(100,101); release.removed_allocations.push(id);
 let result=merge(&mut v,release.clone()); assert_eq!(result,Merged::Applied);
 assert_eq!((v.cursor,v.allocations.len()),(101,0));
 println!("100->101 release applied; cursor=101 allocations=[]");
 let mut old=delta(99,100); old.upsert_allocations.push(a.clone());
 let mut wrong=delta(100,102); wrong.upsert_allocations.push(a);
 let mut full=delta(0,100); full.full=Some(Box::new(old_full));
 for (label,d) in [("duplicate release 100->101",release),("late upsert 99->100",old),("wrong-base upsert 100->102",wrong),("older full replacement at 100",full)]{
   let result=merge(&mut v,d); println!("{label}: {result:?}; cursor={} allocations={:?}",v.cursor,v.allocations.iter().map(|a| &a.record.instance).collect::<Vec<_>>());
   assert_eq!(result,Merged::Ignored); assert_eq!((v.cursor,v.allocations.len()),(101,0));
 }
}
