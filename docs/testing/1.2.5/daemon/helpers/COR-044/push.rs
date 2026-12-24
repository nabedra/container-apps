
// Added for 1.2.5, where the snapshot's rows are `Rows<T>`: `push` keeps them in the order of their keys.
trait Keyed: Clone {
    fn order(a: &Self, b: &Self) -> std::cmp::Ordering;
}
impl Keyed for MachineRecord {
    fn order(a: &Self, b: &Self) -> std::cmp::Ordering { a.id.cmp(&b.id) }
}
impl Keyed for AllocationRecord {
    fn order(a: &Self, b: &Self) -> std::cmp::Ordering { a.instance.cmp(&b.instance) }
}
impl Keyed for App {
    fn order(a: &Self, b: &Self) -> std::cmp::Ordering { a.name.cmp(&b.name) }
}
impl Keyed for (String, Pod, u64) {
    fn order(a: &Self, b: &Self) -> std::cmp::Ordering { (&a.0, &a.1.name, a.2).cmp(&(&b.0, &b.1.name, b.2)) }
}
impl Keyed for (String, Volume) {
    fn order(a: &Self, b: &Self) -> std::cmp::Ordering { (&a.0, &a.1.name).cmp(&(&b.0, &b.1.name)) }
}
trait Push<T> {
    fn push(&mut self, row: T);
}
impl<T: Keyed> Push<T> for crate::state::Rows<T> {
    fn push(&mut self, row: T) {
        let mut rows: Vec<T> = self.iter().cloned().collect();
        rows.push(row);
        rows.sort_by(T::order);
        *self = rows.into();
    }
}
