use nabedra_container_apps::{machine::view::{merge,Merged},types::*};
fn delta(from:u64,to:u64)->ViewDelta {
    ViewDelta { from,to,full:None,upsert_allocations:vec![],removed_allocations:vec![],upsert_secrets:vec![],record:None,registries:None,endpoints:None,connections:None,routes:None,peers:None,sections:None,endpoints_at:0,upsert_endpoints:vec![],removed_endpoints:vec![],endpoints_digest:None }
}
fn main(){
 let machine=MachineId(1); let id=InstanceId::new("fixture","work",0);
 let a=ViewAllocation { record:AllocationRecord {instance:id.clone(),machine,generation:1,state:AllocationState::Active,status:CommittedStatus::Ready,cpu_milli:20,memory_bytes:32,digest:ImageDigest("sha256:fixture".into()),ip:"100.64.0.2".parse().unwrap(),changed_at:99,allocated_at:99},app_env:Default::default(),app_secrets:Default::default(),pod:Pod::default(),volumes:vec![],secret_versions:Default::default(),job:None };
 let mut v=View {machine,cursor:100,settings:ClusterSettings {id:"00000000-0000-4000-8000-000000000001".parse().unwrap(),name:"fixture".into(),pod_cidr:"100.64.0.0/10".parse().unwrap(),machine_prefix:24},record:MachineRecord {id:machine,install_id:"00000000-0000-4000-8000-000000000002".parse().unwrap(),info:MachineInfo {hostname:"fixture".into(),addresses:vec![],advertise:"127.0.0.1:7400".parse().unwrap(),architecture:"x86_64".into(),operating_system:"linux".into(),daemon_version:"fixture".into(),capacity:Default::default(),allocatable:Default::default(),labels:Default::default(),cell:None,ingress:false},state:OperationalState::Active,reachable:true,joined:true,token:None,block:"100.64.0.0/24".parse().unwrap(),changed_at:1},allocations:vec![a.clone()],secrets:vec![],registries:vec![],endpoints:vec![],connections:vec![],routes:vec![],peers:vec![],extra:Default::default(),endpoints_at:0,endpoints_digest:0,sections_hash:0,reach_hash:0};
 let ep=Endpoint{instance:id.clone(),machine,ip:"100.64.0.2".parse().unwrap(),ready:true,ports:vec![8000]};
 v.allocations.clear();
 let base=v;
 let mut checks=0;
 let mut removals=0;
 let mut controls=0;
 for seed in 0u64..500{
   let mut actual=base.clone();
   let mut state=false;
   let mut random=seed+1;
   for step in 1..=16{
     random^=random<<13;
     random^=random>>7;
     random^=random<<17;
     let next=random&1!=0;
     let pos=100+step;
     let mut d=delta(pos-1,pos);
     if next&&!state{d.upsert_allocations.push(a.clone());d.upsert_endpoints.push(ep.clone());}
     if state&&!next{d.removed_allocations.push(id.clone());d.removed_endpoints.push(ep.key());removals+=1;}
     d.endpoints_at=pos;
     d.endpoints_digest=Some(if next{ep.digest()}else{0});
     // Construct the full view from the independent boolean state, not the delta.
     let mut full=base.clone();
     full.cursor=pos;
     full.endpoints_at=pos;
     if next{full.allocations=vec![a.clone()];full.endpoints=vec![ep.clone()];full.endpoints_digest=ep.digest();}
     if state&&!next&&controls==0{
       let mut bad=d.clone();bad.removed_endpoints.clear();
       let mut discarded=actual.clone();
       assert_eq!(merge(&mut discarded,bad),Merged::Drifted);
       assert_ne!(discarded,full);
       println!("negative_control_seed={seed} position={pos} missing_endpoint_removal=Drifted");
       controls+=1;
     }
     assert_eq!(merge(&mut actual,d),Merged::Applied,"seed {seed} step {step}");
     assert_eq!(actual,full,"seed {seed} step {step}");
     state=next;
     checks+=1;
   }
 }
 assert!(removals>0&&controls==1);
 println!("seeds=500 positions_per_seed=16 full_delta_matches={checks} explicit_removals={removals} mismatches=0");
}
